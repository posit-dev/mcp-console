"""Acceptance checks against real sandboxed Console processes; no model calls."""

import asyncio
import base64
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from functools import partial
from pathlib import Path

import duckdb
import httpx2
import pytest
import pytest_asyncio
from chatlas import ChatAnthropic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime
from runtime import Catalog, Session

HERE = Path(__file__).resolve().parents[1]


@pytest.fixture
def catalog(tmp_path):
    catalog = Catalog(tmp_path / "catalog.duckdb")
    try:
        yield catalog
    finally:
        catalog.connection.close()


@pytest_asyncio.fixture
async def open_session(tmp_path, monkeypatch, catalog):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-must-not-reach-console")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.invalid/anthropic")
    private = tmp_path / "private.txt"
    private.write_text("private-server-data")
    clients = []

    async def open_session(dynamic=False):
        session = Session(
            root=tmp_path / "runtime",
            catalog=catalog,
            dynamic=dynamic,
            private_paths=(private,),
        )
        clients.append(session)
        await session.start()
        return session

    try:
        yield open_session
    finally:
        await asyncio.gather(*(client.close() for client in clients))


@pytest.mark.asyncio
async def test_sql_and_named_sessions(open_session):
    session = await open_session()
    result = str(
        await session.send(
            sql="SELECT origin, count(*) AS departures FROM flights GROUP BY origin ORDER BY origin"
        )
    )
    assert "EWR" in result and "120835" in result and "LGA" in result
    # The two 1 a.m. observations when clocks go back are distinct hours.
    assert "26115" in str(
        await session.send(
            session="second",
            sql="SELECT count(DISTINCT (origin, time_hour_utc)) AS n FROM weather",
        )
    )
    result = await session.send(requirements={"action": "get"})
    assert "requirements" in result.structured_content
    other = session.directory.parent / "private" / "future-client" / "private.csv"
    other.parent.mkdir()
    other.write_text("secret\nother-client-secret\n")
    denied = str(await session.send(sql=f"SELECT * FROM read_csv_auto('{other}')"))
    assert "other-client-secret" not in denied
    # DuckDB's file glob reports inaccessible paths as having no matches.
    assert "No files found that match the pattern" in denied


@pytest.mark.asyncio
async def test_sessions_share_read_only_flights_data(open_session):
    session = await open_session()
    # R and SQL share the startup connection, so R can query the views lazily.
    assert "carriers 16" in str(
        await session.send(
            r="cat('carriers', DBI::dbGetQuery(nyc, 'SELECT count(*) AS n FROM airlines')$n, '\\n')"
        )
    )
    output = str(
        await session.send(
            python="""
import errno
import pandas as pd
from pathlib import Path
print('planes', len(pd.read_parquet('nycflights13/planes.parquet')))
try:
    with Path('nycflights13/flights.parquet').open('r+b'):
        raise AssertionError('flight data was writable')
except OSError as error:
    assert error.errno in (errno.EACCES, errno.EPERM, errno.EROFS), error
    print('data-read-only')
"""
        )
    )
    assert "planes 3322" in output and "data-read-only" in output
    assert (HERE / "data/nycflights13/flights.parquet").stat().st_size > 1_000_000


@pytest.mark.asyncio
async def test_analysis_has_only_managed_temporary_writes(open_session):
    session = await open_session()
    output = str(
        await session.send(
            python="""
import errno
from pathlib import Path
import tempfile
try:
    Path('generated.csv').write_text('x\\n1\\n')
except OSError as error:
    assert error.errno in (errno.EACCES, errno.EPERM, errno.EROFS), error
    print('working-directory-read-only')
else:
    raise AssertionError('working directory was writable')
temporary = Path(tempfile.gettempdir()) / 'analysis.csv'
temporary.write_text('x\\n1\\n')
print(temporary.read_text())
"""
        )
    )
    assert "working-directory-read-only" in output
    assert "x\n1" in output


@pytest.mark.asyncio
async def test_show_data_queries_original_tables_read_only(open_session, tmp_path):
    session = await open_session()
    show = next(t for t in session.chat.get_tools() if t.name == "show_data")
    result = await show.func(
        query="SELECT carrier, count(*) AS n FROM flights GROUP BY carrier ORDER BY n DESC; -- by airline",
        title="Flights by carrier",
    )
    assert result.error is None, result.error
    assert result.extra["title"] == "Flights by carrier"
    assert result.extra["rows"] == 16
    assert list(result.extra["data"].columns) == ["carrier", "n"]
    assert "UA" in str(result.value) and "58665" in str(result.value)
    big = await show.func(query="FROM flights", title="All flights")
    assert big.extra["rows"] == 336776 and len(big.extra["data"]) == 5000
    # A fresh sample has a different size. Count the rows in the same preview.
    sample = await show.func(
        query="FROM flights USING SAMPLE 1% (bernoulli) LIMIT 4000",
        title="Sample",
    )
    assert sample.extra["rows"] == len(sample.extra["data"])
    # The queries run in the server process, outside Console's sandbox, so they
    # must not expose its environment or other files, or modify the source data.
    secret = tmp_path / "secret.csv"
    secret.write_text("x\nserver-secret\n")
    for query in (
        "SELECT getenv('ANTHROPIC_API_KEY') AS key",
        f"FROM read_csv('{secret}')",
        "DROP TABLE flights",
        "SET enable_external_access = true",
    ):
        with pytest.raises(duckdb.Error):
            await show.func(query=query, title="Denied")
    planes = await show.func(query="FROM planes -- aircraft", title="Planes")
    assert planes.extra["rows"] == 3322
    # Browsing must scan the same Parquet files, not copy their rows into a
    # second database. Only the five bundled files may be read by this tool.
    catalog = await show.func(
        query="SELECT table_name, table_type FROM information_schema.tables WHERE table_schema = 'main' ORDER BY table_name",
        title="Dataset views",
    )
    assert set(catalog.extra["data"]["table_type"]) == {"VIEW"}
    assert len(catalog.extra["data"]) == 5
    for query in (
        "SELECT 1); SET enable_external_access = true; SELECT (1",
        "SELECT 1); SELECT (2",
        f"FROM read_text('{secret}')",
    ):
        with pytest.raises((ValueError, duckdb.Error)):
            await show.func(query=query, title="Denied")


@pytest.mark.asyncio
async def test_follow_ups_use_task_categories_and_reusable_data(open_session):
    session = await open_session()
    suggest = next(t for t in session.chat.get_tools() if t.name == "suggest_next")
    await session.send(
        sql="SELECT origin, count(*) AS flights FROM flights GROUP BY origin ORDER BY origin"
    )
    questions = {
        "plot_question": "Chart the flight counts by airport?",
        "investigate_question": "How do flight counts change by month?",
        "method_question": "How concentrated are flights across airports?",
    }
    with pytest.raises(
        ValueError, match="Visualize in R, Investigate in SQL, and Model in Python"
    ):
        await suggest.func(
            plot_language="Python",
            investigate_language="Python",
            method_language="Python",
            **questions,
        )
    with pytest.raises(ValueError, match="Model in Python"):
        await suggest.func(
            plot_language="R",
            investigate_language="SQL",
            method_language="R",
            **questions,
        )
    languages = {
        "plot_language": "R",
        "investigate_language": "SQL",
        "method_language": "Python",
    }
    for invalid in ({"options": ["A", "B"]}, None, " "):
        with pytest.raises(ValueError, match="nonempty"):
            await suggest.func(**languages, **(questions | {"plot_question": invalid}))
    assert session.suggestions == []
    await suggest.func(**languages, **questions)
    assert session.suggestions == [
        ("visualize", "R", questions["plot_question"]),
        ("investigate", "SQL", questions["investigate_question"]),
        ("method", "Python", questions["method_question"]),
    ]
    # A note or poll does not invalidate the choices or consume the SQL result.
    await session.send(note="Keep the airport summary for the next question.")
    await session.send()
    assert len(session.suggestions) == 3
    assert "3 airports" in str(
        await session.send(
            r="airport_counts <- .console$sql_last_result(); cat(nrow(airport_counts), 'airports')"
        )
    )
    assert session.suggestions == []
    # Replacing choices before the answer finishes must not advance the rotation.
    await suggest.func(**languages, **questions)
    # Python can now use a named R frame without opening another SQL connection.
    assert "336776 flights" in str(
        await session.send(
            python="counts = r.airport_counts; print(int(counts['flights'].sum()), 'flights')"
        )
    )
    assert session.suggestions == []
    await suggest.func(**languages, **questions)
    assert session.suggestions == [
        ("visualize", "R", questions["plot_question"]),
        ("investigate", "SQL", questions["investigate_question"]),
        ("method", "Python", questions["method_question"]),
    ]
    show = next(t for t in session.chat.get_tools() if t.name == "show_data")
    await show.func(query="FROM airlines", title="Airlines")
    assert session.suggestions == []


@pytest.mark.asyncio
async def test_chatlas_tool_loop_keeps_images_and_clears_stale_suggestions(
    open_session, monkeypatch
):
    # Script only the model responses; chatlas and the Console runtime are real.
    responses = iter(
        [
            [
                {
                    "type": "tool_use",
                    "id": "choices",
                    "name": "suggest_next",
                    "input": {
                        "plot_language": "R",
                        "plot_question": "Plot delays?",
                        "investigate_language": "SQL",
                        "investigate_question": "Compare airports?",
                        "method_language": "Python",
                        "method_question": "Model delays?",
                    },
                }
            ],
            [
                {
                    "type": "tool_use",
                    "id": "plot",
                    "name": "send",
                    "input": {
                        "r": "plot(1:3); cat('plot complete\\n')",
                    },
                }
            ],
            [{"type": "text", "text": "Analysis complete."}],
        ]
    )
    requests = []
    suggestion_counts = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        suggestion_counts.append(len(session.suggestions))
        content = next(responses)
        return httpx2.Response(
            200,
            json={
                "id": f"message-{len(requests)}",
                "type": "message",
                "role": "assistant",
                "model": runtime.MODEL,
                "content": content,
                "stop_reason": "tool_use"
                if content[0]["type"] == "tool_use"
                else "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:

        def chat(**kwargs):
            kwargs["kwargs"]["http_client"] = client
            return ChatAnthropic(**kwargs)

        monkeypatch.setattr(runtime, "ChatAnthropic", chat)
        session = await open_session()
        await session.chat.chat_async("Draw a plot.", stream=False, echo="none")
        assert suggestion_counts == [0, 3, 0]
        send = next(tool for tool in requests[0]["tools"] if tool["name"] == "send")
        assert send["description"]
        assert {
            "r",
            "python",
            "sql",
            "session",
            "requirements",
            "stdin",
            "control",
            "note",
            "timeout_ms",
        } <= send["input_schema"]["properties"].keys()
        # Console identity is available to the app and stays out of model input.
        server_info = "io.modelcontextprotocol/serverInfo"
        result = session.chat.get_turns()[-2].contents[0]
        assert result.extra[server_info]["name"] == "mcp-console"
        assert server_info not in json.dumps(requests[-1]["messages"])
        # The model receives actual image content, not an HTML tag or placeholder.
        content = requests[-1]["messages"][-1]["content"]
        assert content[0]["type"] == "tool_result"
        image = next(item for item in content if item["type"] == "image")
        assert image["source"]["media_type"] == "image/png"
        assert base64.b64decode(image["source"]["data"]).startswith(
            b"\x89PNG\r\n\x1a\n"
        )


@pytest.mark.asyncio
async def test_follow_up_plots_alternate_with_one_choice_per_language(
    open_session, monkeypatch
):
    session = await open_session()
    suggest = next(t for t in session.chat.get_tools() if t.name == "suggest_next")
    languages = iter([("R", "Python"), ("Python", "R"), ("R", "Python")])

    # Only replace the model's stream; the SQL cells run in real Console.
    async def model_stream(prompt, **kwargs):
        async def chunks():
            plot, model = next(languages)
            await session.send(sql="SELECT 1 AS answer")
            questions = {
                "plot_question": "Plot the distributions?",
                "investigate_question": "How do delays vary by airport?",
                "method_question": "Estimate uncertainty with a bootstrap?",
                "investigate_language": "SQL",
            }
            with pytest.raises(ValueError, match=f"Visualize in {plot}"):
                await suggest.func(
                    plot_language=model, method_language=plot, **questions
                )
            for _ in range(2):
                await suggest.func(
                    plot_language=plot, method_language=model, **questions
                )
            yield "Analysis complete."

        return chunks()

    monkeypatch.setattr(session.chat, "stream_async", model_stream)
    for plot, model in (("R", "Python"), ("Python", "R"), ("R", "Python")):
        assert [chunk async for chunk in session.stream("Compare delays?")]
        assert [(kind, language) for kind, language, _ in session.suggestions] == [
            ("visualize", plot),
            ("investigate", "SQL"),
            ("method", model),
        ]


@pytest.mark.asyncio
async def test_turn_deadline_does_not_cancel_the_consumer(open_session, monkeypatch):
    session = await open_session()

    async def model_stream(prompt, **kwargs):
        async def chunks():
            yield "First"
            yield "Second"

        return chunks()

    monkeypatch.setattr(session.chat, "stream_async", model_stream)
    loop = asyncio.get_running_loop()
    async with contextlib.aclosing(session.stream("Count flights")) as stream:
        assert await anext(stream) == "First"
        # Move past the turn deadline while ShinyChat is delivering the chunk.
        now = loop.time
        with monkeypatch.context() as clock:
            clock.setattr(loop, "time", lambda: now() + 181)
            delivered = asyncio.Event()
            loop.call_later(0, delivered.set)
            await delivered.wait()
            with pytest.raises(TimeoutError):
                await anext(stream)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [duckdb.InterruptException, duckdb.ParserException])
async def test_cancelling_table_query_interrupts_before_closing(
    open_session, catalog, monkeypatch, failure
):
    session = await open_session()
    show = next(t for t in session.chat.get_tools() if t.name == "show_data")
    started = asyncio.Event()
    executing = threading.Event()
    released = threading.Event()
    finished = threading.Event()
    interrupted = asyncio.Event()
    loop = asyncio.get_running_loop()
    connection = catalog.connection

    class GatedCursor:
        """Hold the external SQL operation at an explicit cancellation checkpoint."""

        def extract_statements(self, query):
            return connection.extract_statements(query)

        def execute(self, query):
            loop.call_soon_threadsafe(started.set)
            released.wait()
            finished.set()
            # DuckDB may report its own failure before observing the interrupt.
            raise failure("query stopped")

        def interrupt(self):
            interrupted.set()
            # DuckDB clears interrupts issued before execution starts.
            if executing.is_set():
                released.set()

        def close(self):
            assert finished.is_set(), "Closed while the query was still running"

    class QueryConnection:
        def cursor(self):
            return GatedCursor()

    with monkeypatch.context() as patch:
        patch.setattr(catalog, "connection", QueryConnection())
        query = asyncio.create_task(show.func(query="SELECT 1", title="Waiting"))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            query.cancel()
            await asyncio.wait_for(interrupted.wait(), timeout=5)
            executing.set()
            if failure is duckdb.ParserException:
                # Stop can cancel the cleanup wait as a SQL error arrives.
                query.cancel()
                released.set()
            done, _ = await asyncio.wait({query}, timeout=5)
            assert done, "Stop missed the start of the query"
            with pytest.raises(asyncio.CancelledError):
                await query
            assert finished.is_set()
        finally:
            released.set()
            # A failed dispatch never enters execute() to signal finished.
            query.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await query


@pytest.mark.asyncio
async def test_report_includes_an_answer_before_the_first_cell(
    open_session, tmp_path, monkeypatch
):
    # A project recording directory beside the data must not receive chat logs.
    recordings = tmp_path / "data" / ".agents" / "console"
    recordings.mkdir(parents=True)
    data = tmp_path / "data" / "nycflights13"
    data.symlink_to(runtime.DATA)
    monkeypatch.setattr(runtime, "DATA", data)
    session = await open_session()
    reports = await session.reports("There are five tables.")
    assert "There are five tables." in reports["analysis.qmd"]
    assert not any(recordings.iterdir())


@pytest.mark.asyncio
async def test_report_renders_beside_the_data(open_session, tmp_path):
    session = await open_session()
    await session.send(note="**Question:** How many flights left each airport?")
    await session.send(sql="SELECT DISTINCT origin FROM flights ORDER BY origin")
    # Reusing the startup variable must not replace the selected connection.
    await session.send(r="nyc <- .console$sql_last_result(2)")
    lookup = await session.send(
        python="print('second airport', r.nyc.loc[1, 'origin'])"
    )
    assert "second airport JFK" in str(lookup)
    await session.send(r="options(warn = 2)")
    await session.send(sql="CREATE TEMP TABLE codes (origin VARCHAR)")
    await session.send(sql="INSERT INTO codes VALUES ('EWR')")
    await session.send(
        sql="CREATE TEMP TABLE counts AS SELECT origin, count(*) AS n FROM flights GROUP BY origin;\n"
        "SELECT * FROM counts"
    )
    # A rejected fetch leaves all rows available for the corrected call.
    await session.send(
        r="tryCatch(.console$sql_last_result(-1), error = function(e) cat('invalid', 'count'))"
    )
    await session.send(
        r="departures <- .console$sql_last_result()\ncat('busiest', max(departures$n), '\\n')"
    )
    await session.send(python="print('total', int(r.departures['n'].sum()))")
    # Preview the full DuckDB struct and keep its fields available in R.
    await session.send(sql="SELECT arg_max(f, dep_delay) AS worst FROM flights f")
    await session.send(r="cat('delay', .console$sql_last_result()$worst$dep_delay)")
    reports = await session.reports("EWR had the most departures.")
    report = reports["analysis.qmd"]
    assert report.index("**Question:**") < report.index("GROUP BY origin")
    assert report.index("r.departures") < report.index("EWR had the most")
    output = await knit_report(report, tmp_path)
    assert "second airport JFK" in output, output
    assert "invalid count" in output, output
    assert "120835" in output and "busiest 120835" in output, output
    assert "total 336776" in output, output
    assert "worst.tailnum" in output and "N384HA" in output, output
    assert "delay 1301" in output, output
    assert "converted from warning" not in output, output
    assert "Error" not in output, output


@pytest.mark.asyncio
async def test_report_discards_results_after_failed_sql(open_session, tmp_path):
    session = await open_session()
    await session.send(sql="SELECT 'JFK' AS origin")
    await session.send(sql="SELECT * FROM missing_table")
    await session.send(r=".console$sql_last_result()")
    reports = await session.reports("The second query failed.")
    output = await knit_report(reports["analysis.qmd"], tmp_path)
    assert "No retained R SQL result" in output, output


async def knit_report(report: str, tmp_path: Path) -> str:
    # Run the downloaded cells outside Console, beside the bundled data.
    (tmp_path / "report").mkdir()
    (tmp_path / "report" / "nycflights13").symlink_to(HERE / "data" / "nycflights13")
    (tmp_path / "report" / "analysis.qmd").write_text(report)
    knit = await asyncio.create_subprocess_exec(
        "Rscript",
        "-e",
        "knitr::knit('analysis.qmd', quiet = TRUE)",
        cwd=tmp_path / "report",
        env=os.environ | {"RETICULATE_PYTHON": sys.executable},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    stdout, _ = await knit.communicate()
    assert knit.returncode == 0, stdout.decode()
    return (tmp_path / "report" / "analysis.md").read_text()


@pytest.mark.asyncio
async def test_sql_only_report_uses_r_setup(open_session):
    session = await open_session()
    await session.send(note="Count airlines")
    await session.send(sql="SELECT count(*) FROM airlines")
    reports = await session.reports("There were 16 airlines.")
    assert "engine: knitr\n" in reports["analysis.qmd"].split("---\n")[1]


@pytest.mark.asyncio
async def test_export_keeps_independent_sessions_separate(open_session):
    session = await open_session()
    first = "first_worker_only <- 42"
    second = "stopifnot(!exists('first_worker_only'))"
    await session.send(r=first)
    # The model can finish the turn while a named worker is starting.
    await session.send(session="second", r=second, timeout_ms=0)
    reports = await session.reports("The sessions are independent.")
    assert len(reports) == 2
    for name, report in reports.items():
        assert f"render {name}" in report
    assert first in reports["analysis.qmd"]
    assert second not in reports["analysis.qmd"]
    assert second in reports["analysis-2.qmd"]
    assert first not in reports["analysis-2.qmd"]


@pytest.mark.asyncio
async def test_duckdb_connections_do_not_ask_for_a_home(
    open_session, tmp_path, monkeypatch
):
    # Posit Connect's HOME has no ~/.duckdb, so an interactive R would ask
    # whether to create one. Keep the R packages visible from the new HOME.
    libraries = await asyncio.create_subprocess_exec(
        "Rscript", "-e", "cat(.libPaths(), sep = ':')", stdout=asyncio.subprocess.PIPE
    )
    stdout, _ = await libraries.communicate()
    monkeypatch.setenv("R_LIBS", stdout.decode())
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    session = await open_session()
    output = str(
        await session.send(
            r="con <- DBI::dbConnect(duckdb::duckdb())\n"
            "cat('rows', DBI::dbGetQuery(nyc, 'SELECT count(*) AS n FROM planes')$n,\n"
            "  DBI::dbGetQuery(con, 'SELECT 1 AS n')$n, '\\n')"
        )
    )
    assert "rows 3322 1" in output, output
    assert not (home / ".duckdb").exists()


@pytest.mark.asyncio
async def test_prepared_environments_are_the_default(
    open_session, tmp_path, monkeypatch
):
    # Posit Connect restores the bundle's R packages into R_LIBS and its
    # Python requirements into the app's own environment.
    library = tmp_path / "connect-r-library"
    library.mkdir()
    monkeypatch.setenv("R_LIBS", str(library))
    session = await open_session()
    assert f"prefix {sys.prefix}" in str(
        await session.send(python="import sys, shiny\nprint('prefix', sys.prefix)")
    )
    assert "library TRUE" in str(
        await session.send(
            r=f"cat('library', normalizePath('{library}') %in% .libPaths(), '\\n')"
        )
    )
    with pytest.raises(RuntimeError, match="managed Python requirements are disabled"):
        await session.send(requirements={"python": ["humanize"]})


@pytest.mark.asyncio
async def test_dynamic_resolution_prepares_managed_environments(open_session):
    session = await open_session(dynamic=True)
    await session.send(requirements={"python": ["humanize"]})
    assert "12,345" in str(
        await session.send(python="import humanize\nprint(humanize.intcomma(12345))")
    )
    assert "app-only absent" in str(
        await session.send(
            python="import importlib.util\n"
            "print('app-only', 'absent' if importlib.util.find_spec('shiny') is None else 'present')"
        )
    )


@pytest.mark.asyncio
async def test_persistent_r_and_python(open_session):
    session = await open_session()
    assert "python-created" in str(
        await session.send(python="values = [3, 6, 9]\nprint('python-created')")
    )
    assert "python-total 18" in str(
        await session.send(python="print('python-total', sum(values))")
    )
    assert "r-created" in str(
        await session.send(r="r_values <- c(2, 4, 6); cat('r-created\\n')")
    )
    assert "r-total 12" in str(
        await session.send(r="cat('r-total', sum(r_values), '\\n')")
    )
    for source in (
        {"r": "plot(r_values, main = 'R sample plot')"},
        {"python": "import matplotlib.pyplot as plt\nplt.plot(values)\nplt.show()"},
    ):
        result = await session.send(**source)
        assert result.images, result.text
        assert result.images[0].mime_type == "image/png"
        assert base64.b64decode(result.images[0].data).startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_close_can_retry_directory_cleanup(open_session, monkeypatch):
    session = await open_session()
    private = session.root / "private" / session.directory.name
    remove = shutil.rmtree

    def busy(path, *args, **kwargs):
        if path == session.directory:
            raise PermissionError("Directory busy")
        return remove(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", busy)
        with pytest.raises(PermissionError, match="Directory busy"):
            await session.close()
    assert not private.exists()
    await asyncio.gather(session.close(), session.close())
    assert not session.directory.exists()


@pytest.mark.asyncio
async def test_concurrent_clients_and_cleanup(open_session):
    first = await open_session()
    await first.send(python="tenant_value = 'first-client'")
    # Open the second client after the first policy is already installed.
    second = await open_session()
    await second.send(python="tenant_value = 'second-client'")
    third = await open_session()
    assert "third-client" in str(await third.send(python="print('third-client')"))
    output = str(
        await first.send(python="import tempfile; print(tempfile.gettempdir())")
    )
    first_temp = Path(output.strip())
    pending = await first.send(
        python="""
from pathlib import Path
import time
temporary = Path(tempfile.gettempdir())
(temporary / 'ready').write_text('ready')
while not (temporary / 'release').exists():
    time.sleep(0.01)
print('first-finished', tenant_value)
""",
        timeout_ms=0,
    )
    assert "running" in str(pending)
    async with asyncio.timeout(30):
        while not (first_temp / "ready").exists():
            await asyncio.sleep(0.01)
    try:
        # Completion while the first client is gated proves concurrent progress.
        async with asyncio.timeout(30):
            output = str(await second.send(python="print(tenant_value)"))
        assert "second-client" in output
        assert not (first_temp / "release").exists()
    finally:
        (first_temp / "release").write_text("release")
    assert "first-finished first-client" in str(await first.send())
    # Server recordings stay unreadable even when a later client creates them.
    later_file = second.root / "private" / second.directory.name / "private.txt"
    later_file.write_text("later-client-data")
    # Linux masks denied directories, so the worker can see a missing file.
    assert later_file.read_text() == "later-client-data"
    output = str(
        await first.send(
            python=f"""
from pathlib import Path
try:
    Path({str(later_file)!r}).read_text()
except (PermissionError, FileNotFoundError):
    print('recordings-read-denied')
else:
    raise AssertionError('server recordings were readable')
"""
        )
    )
    assert "recordings-read-denied" in output
    previous_directory = first.directory
    await first.close()
    replacement = await open_session()
    assert replacement.directory != previous_directory
    assert not previous_directory.exists()
    assert not first_temp.exists()
    output = str(
        await replacement.send(
            python="""
from pathlib import Path
assert 'tenant_value' not in globals()
assert not Path('ready').exists()
assert not Path('release').exists()
print('replacement-is-fresh')
"""
        )
    )
    assert "replacement-is-fresh" in output
    assert "second-client" in str(await second.send(python="print(tenant_value)"))


@pytest.mark.asyncio
async def test_credentials_and_host_files_are_protected(open_session, tmp_path):
    session = await open_session()
    private = tmp_path / "private.txt"
    outside = tmp_path / "outside.txt"
    output = str(
        await session.send(
            python=f"""
import errno
import os
from pathlib import Path
assert not os.environ.get('ANTHROPIC_API_KEY')
assert not os.environ.get('ANTHROPIC_BASE_URL')
try:
    Path({str(private)!r}).read_text()
except OSError as error:
    assert error.errno in (errno.EACCES, errno.EPERM), error
else:
    raise AssertionError('private server file was readable')
try:
    Path({str(outside)!r}).write_text('unauthorized')
except OSError as error:
    assert error.errno in (errno.EACCES, errno.EPERM, errno.EROFS), error
else:
    raise AssertionError('host file write succeeded')
print('secrets-and-host-protected')
"""
        )
    )
    assert "secrets-and-host-protected" in output
    assert not outside.exists()
    assert "r-key-absent" in str(
        await session.send(
            r="stopifnot(Sys.getenv('ANTHROPIC_API_KEY') == ''); cat('r-key-absent\\n')"
        )
    )
    connected = asyncio.Event()

    def accept_connection(reader, writer):
        connected.set()
        writer.close()

    # A real listener distinguishes a policy denial from an unavailable service.
    async with await asyncio.start_server(accept_connection, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        output = str(
            await session.send(
                python=f"""
import socket
try:
    socket.create_connection(('127.0.0.1', {port}), timeout=3)
except OSError as error:
    assert error.errno in (errno.EACCES, errno.EPERM), error
    print('network-denied')
else:
    raise AssertionError('worker connected to the host network')
"""
            )
        )
        assert "network-denied" in output
        assert not connected.is_set()


@pytest.mark.asyncio
async def test_cancelled_startup_retires_stalled_server(tmp_path, monkeypatch, catalog):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "unused-by-this-test")
    # A real Console answers discovery. This server reads it and waits for
    # the client to close stdin without sending any response.
    ready = tmp_path / "initializing"
    server = tmp_path / "stalled-console"
    server.write_text(
        f"""#!{sys.executable}
import os
from pathlib import Path
import sys
sys.stdin.readline()
pid = Path({str(tmp_path / "pid")!r})
pid.write_text(str(os.getpid()))
pid.rename({str(ready)!r})
sys.stdin.read()
"""
    )
    server.chmod(0o700)
    monkeypatch.setattr(
        runtime.mcp_console,
        "AsyncMCPConsole",
        partial(runtime.mcp_console.AsyncMCPConsole, command=server),
    )
    session = Session(tmp_path / "runtime", catalog)
    opening = asyncio.create_task(session.start())
    pid = None
    try:
        async with asyncio.timeout(30):
            while not ready.exists():
                await asyncio.sleep(0.01)
        pid = int(ready.read_text())
        opening.cancel()
        done, _ = await asyncio.wait({opening}, timeout=10)
        assert done, "Stop is waiting for the stalled child to complete registration"
        with pytest.raises(asyncio.CancelledError):
            await opening
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        pid = None
        assert not session.directory.exists()
    finally:
        if pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
        with contextlib.suppress(asyncio.CancelledError):
            await opening
        await session.close()


@pytest.mark.asyncio
async def test_connect_r_home_outside_path(open_session, monkeypatch):
    # Connect can provide R_HOME without putting R on PATH.
    home = await asyncio.to_thread(subprocess.check_output, ["R", "RHOME"], text=True)
    monkeypatch.setenv("R_HOME", home.strip())
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join(
            entry
            for entry in os.environ["PATH"].split(os.pathsep)
            if not (Path(entry) / "R").exists()
        ),
    )
    session = await open_session()
    assert "r-selected" in str(await session.send(r="cat('r-selected\\n')"))


def test_missing_private_path_is_rejected(tmp_path, catalog):
    with pytest.raises(FileNotFoundError):
        Session(
            tmp_path / "runtime",
            catalog,
            private_paths=(tmp_path / "misspelled-secret-directory",),
        )
