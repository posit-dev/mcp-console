"""Disabled providers are absent from the interface and every session."""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.requirements.test_actions import inspect
from boundaries.client_server.sql.test_startup import captured_configuration, configure
from support.client import McpClient
from support.control import ControlClient
from support.execution import RUNTIME, Execution, executions
from support.normalization import code
from support.r import r_test_environment
from support.records import Transcript, TranscriptWithCompanions
from support.requirements import POSIX, R, SQL, command, requires


@requires(R, SQL)
@executions(RUNTIME)
def test_disabled_r_keeps_existing_python_and_native_sql(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        environment, _ = r_test_environment()
        profile = root / "profile.R"
        profile.write_text('stop("disabled R must not run its profile")\n')
        environment.update(
            R_PROFILE_USER=str(profile), RETICULATE_PYTHON=sys.executable
        )
        # fmt: python
        startup = code("""
            import sqlite3

            db = sqlite3.connect(":memory:")
            _ = db.execute("CREATE TABLE selected AS SELECT 42 AS answer")
            _console.sql_connection(db)
            """)
        config = configure(root, "python", startup)
        with McpClient(
            binary,
            execution.serve("-c", "r.enabled=false", "-c", "python.enabled=true"),
            environment,
            root,
            use_r_startup_files=True,
        ) as client:
            client.initialize_and_list_tools()
            client.expect(
                # fmt: python
                python=code("""
                    import builtins
                    import os
                    import sys

                    assert not hasattr(builtins, "r")
                    assert os.path.samefile(sys.executable, os.environ["RETICULATE_PYTHON"])
                    assert _console.sql_connection() is db
                    answer = 42
                    """),
            )
            client.expect("answer\n------\n42\n", sql="SELECT * FROM selected")
            assert client.send(r="1", control="restart")["isError"]
            assert client.send(requirements={"r": ["cli"]}, python="answer = 0")[
                "isError"
            ]
            client.expect("42\n", python="answer")
            client.expect("1\n", session="other", python="1")
            client.expect(
                "[worker stopped: in-memory state lost]\n[stopped]",
                session="other",
                control="restart",
            )
            client.expect(
                "[starting new worker]\nanswer\n------\n42\n",
                session="other",
                sql="SELECT * FROM selected",
            )
            return [captured_configuration(config), *client.finish()]


@requires(SQL, command("uv"))
@executions(RUNTIME)
def test_hidden_python_provides_sql_without_r(
    binary: Path, execution: Execution
) -> Transcript:
    with McpClient(
        binary,
        execution.serve(
            "-c", "r.enabled=false", "-c", "languages=[sql]", "-c", "python={}"
        ),
        os.environ | {"R_HOME": "/missing-r"},
    ) as client:
        client.initialize_and_list_tools()
        client.expect("answer\n------\n42\n", sql="SELECT 42 AS answer")
        manifest = inspect(client)
        assert "duckdb" in manifest["requirements"]["python"]
        assert "r" not in manifest["requirements"]
        assert not manifest["runtime_requirements"]["r"]
        return client.finish()


@requires(POSIX, R, SQL)
@executions(RUNTIME)
def test_hidden_r_provides_sql_without_python(
    binary: Path, execution: Execution
) -> TranscriptWithCompanions:
    with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
        root = Path(temporary)
        endpoint = root / "control.sock"
        with McpClient(
            binary,
            execution.serve(
                "--control-socket",
                str(endpoint),
                "-c",
                "python.enabled=false",
                "-c",
                "languages=[sql]",
            ),
            os.environ | {"RETICULATE_PYTHON": str(root / "missing")},
            root,
        ) as client:
            client.initialize_and_list_tools()
            client.expect(
                "# A tibble: 1 × 1\n   answer\n  <int32>\n1      42\n",
                sql="SELECT 42 AS answer",
            )
            manifest = inspect(client)
            assert set(manifest["requirements"]) == {"r", "duckdb"}
            for group in ("requirements", "runtime_requirements"):
                assert "reticulate" not in manifest[group]["r"]
                assert "duckdb" in manifest[group]["r"]
            assert client.send(python="1")["isError"]
            assert client.send(requirements={"python_version": ["3.14"]})["isError"]
            refused = client.send(
                control="restart", requirements={"action": "set", "exclude_newer": None}
            )
            assert refused["isError"], refused
            with ControlClient(endpoint) as control:
                result = control.request(
                    op="evaluate",
                    language="r",
                    busy="wait",
                    wait_ms=30000,
                    # fmt: r
                    code=code("""
                        stopifnot(
                          !exists("py"),
                          !exists("py_eval"),
                          DBI::dbIsValid(.console$sql_connection()),
                          .console$sql_last_result()$answer == 42L
                        )
                        """),
                )
                assert not result["result"]["isError"], result
                for mode in ("serial", "immediate"):
                    result = control.request(
                        op="evaluate", execution=mode, language="python", code="1"
                    )
                    assert "python.enabled" in result["error"]["message"], result
                result = control.request(
                    op="prepare", requirements={"python": ["numpy"]}
                )
                assert "python.enabled" in result["error"]["message"], result
                result = control.request(
                    op="add_tool", name="read", description="Read."
                )
                assert "python.enabled" in result["error"]["message"], result
                assert control.request(op="requirements")["result"] == manifest
                declaration = control.request(op="manifest")["result"]
                assert declaration == manifest["requirements"]
                control.wait_for_idle(client)
                prepared = control.request(op="prepare", requirements=declaration)[
                    "result"
                ]
                assert prepared["status"] == "prepared", prepared
                assert prepared["requirements"] == declaration
            return TranscriptWithCompanions(
                client.finish(), {"control.yaml": control.transcript}
            )


@requires(R, command("uv"))
@executions(RUNTIME)
def test_disabled_sql_preserves_language_bridges(
    binary: Path, execution: Execution
) -> Transcript:
    with McpClient(
        binary,
        execution.serve("-c", "sql.enabled=false", "-c", "python={}"),
    ) as client:
        client.initialize_and_list_tools()
        client.expect(
            # fmt: r
            r=code("""
                stopifnot(!exists(".console"), !"duckdb" %in% loadedNamespaces())
                answer <- 42L
                """),
        )
        client.expect(
            # fmt: python
            python=code("""
                import builtins
                import sys

                assert not hasattr(builtins, "_console") and "duckdb" not in sys.modules
                shared = r.answer
                """),
        )
        client.expect("42\n", r="cat(py$shared, '\\n', sep = '')")
        manifest = inspect(client)
        assert "duckdb" not in manifest["requirements"]
        for group in ("requirements", "runtime_requirements"):
            assert "duckdb" not in manifest[group]["r"]
        assert client.send(sql="SELECT 1")["isError"]
        assert client.send(requirements={"duckdb": ["fts"]})["isError"]
        client.expect(
            # fmt: r
            r=code("""
                connection <- DBI::dbConnect(duckdb::duckdb())
                stopifnot(DBI::dbGetQuery(connection, "SELECT 42 AS answer")$answer == 42)
                DBI::dbDisconnect(connection)
                """),
            requirements={"r": ["duckdb"]},
        )
        return client.finish()


@requires(R)
@executions(RUNTIME)
def test_r_only_runs_native_profile(binary: Path, execution: Execution) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        environment, _ = r_test_environment()
        profile = root / "profile.R"
        profile.write_text("from_profile <- 42L\n")
        environment.update(
            R_PROFILE_USER=str(profile),
            RETICULATE_PYTHON=str(root / "missing"),
            UV_OFFLINE="0",
            COLUMNS="73",
        )
        with McpClient(
            binary,
            execution.serve(
                "-c",
                "python.enabled=false",
                "-c",
                "sql.enabled=false",
                "-c",
                "r.resolution=disabled",
            ),
            environment,
            root,
            use_r_startup_files=True,
        ) as client:
            client.initialize_and_list_tools()
            client.expect(
                "[1] 42\n",
                # fmt: r
                r=code("""
                    stopifnot(
                      !exists("py"),
                      !exists(".console"),
                      Sys.getenv("UV_OFFLINE") == "1",
                      Sys.getenv("COLUMNS") == "200"
                    )
                    from_profile
                    """),
            )
            return client.finish()


@requires(command("uv"))
@executions(RUNTIME)
def test_managed_python_only_skips_duckdb_defaults(
    binary: Path, execution: Execution
) -> Transcript:
    with McpClient(
        binary,
        execution.serve(
            "-c", "r.enabled=false", "-c", "sql.enabled=false", "-c", "python={}"
        ),
    ) as client:
        client.initialize_and_list_tools()
        tool = client.transcript[-1]["result"]["tools"][0]
        client.expect(python="import numpy as np; answer = int(np.sum([40, 2]))")
        refused = client.send(
            control="restart", requirements={"action": "set", "r": []}
        )
        assert refused["isError"], refused
        client.expect("42\n", python="answer")
        manifest = inspect(client)["requirements"]
        assert "duckdb" not in manifest["python"]
        fields = tool["inputSchema"]["properties"]["requirements"]["properties"]
        assert set(manifest) == set(fields) - {"action"}
        replay = client.send(requirements={"action": "set", **manifest})
        assert not replay["isError"], replay
        client.expect(
            # fmt: python
            python=code("""
                import builtins
                import duckdb

                assert not hasattr(builtins, "r") and not hasattr(builtins, "_console")
                assert duckdb.sql("select 42").fetchall() == [(42,)]
                """),
            requirements={"python": ["duckdb"]},
        )
        assert "duckdb" not in inspect(client)["requirements"]
        return client.finish()


@requires(R, command("uv"))
@executions(RUNTIME)
def test_disabling_sql_keeps_hidden_python_preparation(
    binary: Path, execution: Execution
) -> Transcript:
    environment = os.environ.copy()
    environment.pop("RETICULATE_PYTHON", None)
    with McpClient(
        binary,
        execution.serve("-c", "languages=[r,sql]", "-c", "sql.enabled=false"),
        environment,
    ) as client:
        client.initialize_and_list_tools()
        client.expect(
            "[1] 42\n",
            r='py_eval("40 + 2")',
            requirements={"python": ["numpy"]},
        )
        return client.finish()
