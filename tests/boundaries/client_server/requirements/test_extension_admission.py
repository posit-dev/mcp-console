"""First-cell requirements across DuckDB provider selection and worker replacement."""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from support.assertions import last_tool_text
from support.client import McpClient
from support.discovery import discovery_environment
from boundaries.client_server.server.test_startup import wait_for_send_admission
from boundaries.client_server.sql.test_startup import configure
from support.execution import DIRECT, Execution, executions
from support.normalization import code
from support.r import r_test_environment
from support.records import Transcript
from support.requirements import POSIX, R, SQL, command, requires
from support.resolvers import preseeded_duckdb_python


def declaration(client: McpClient) -> dict:
    result = client.send(session="candidate", requirements={"action": "get"})
    assert result.get("isError") is False, result
    return result["structuredContent"]["requirements"]


@requires(R, POSIX, SQL, command("uv"))
@executions(DIRECT)
def test_rejected_first_extension_discards_the_python_addition(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env, _ = r_test_environment()
        args = execution.serve(
            "-c",
            "r.resolution=disabled",
            "-c",
            "python.managed.packages=[]",
        )
        with McpClient(binary, args, env, root) as client:
            client.initialize_and_list_tools()
            result = client.send(
                session="candidate",
                requirements={"python": ["six"], "duckdb": ["fts"]},
                python="from pathlib import Path; Path('cell-ran').touch()",
            )
            assert result.get("isError") and "r.resolution=disabled" in str(result), (
                result
            )
            assert not (root / "cell-ran").exists()
            retained = declaration(client)
            assert retained["python"] == [] and retained["duckdb"] == [], retained
            client.expect("2\n", session="candidate", python="1 + 1")
            return client.finish()


@requires(R, POSIX, SQL, command("uv"))
@executions(DIRECT)
def test_rejected_first_extension_discards_its_stdin(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env, _ = r_test_environment()
        args = execution.serve(
            "-c",
            "r.resolution=disabled",
            "-c",
            "python.managed.packages=[]",
        )
        with McpClient(binary, args, env, root) as client:
            client.initialize_and_list_tools()
            result = client.send(
                session="candidate",
                requirements={"duckdb": ["fts"]},
                python="raise AssertionError('rejected source')",
                stdin="rejected line\n",
            )
            assert result.get("isError") and "r.resolution=disabled" in str(result), (
                result
            )
            client.expect(
                '[input requested: ""]\naccepted line\n',
                session="candidate",
                python="print(input())",
                stdin="accepted line\n",
            )
            return client.finish()


@requires(R, POSIX, SQL, command("uv"), command("ir"))
@executions(DIRECT)
def test_replacement_drops_the_failed_workers_extension_request(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env, _ = r_test_environment()
        profile = root / "startup.R"
        # Only the named worker is launched while the fixture file exists.
        profile.write_text(
            'if (interactive() && file.exists("exit-at-startup")) quit("no", status = 7L)\n'
        )
        env["R_PROFILE_USER"] = str(profile)
        env["MCP_CONSOLE_DUCKDB_EXTENSION_DIRECTORY"] = str(root / "extensions")
        args = execution.serve(
            "-c", "cache=host", "-c", "r.packages=[]", "-c", f"python={sys.executable}"
        )
        with McpClient(binary, args, env, root, use_r_startup_files=True) as client:
            client.transcript.append(
                {
                    "scenario": "A replacement selects an empty extension set after the first worker exits.",
                    "fixture": "The named worker exits from its R profile before it can open its SQL connection.",
                }
            )
            client.initialize_and_list_tools()
            client.expect("[1] 2\n", r="1 + 1")
            trigger = root / "exit-at-startup"
            trigger.touch()
            result = client.send(
                session="candidate",
                requirements={"duckdb": ["parquet"]},
                r="stop('rejected source')",
            )
            assert result.get("isError") and "worker" in str(result), result
            assert "parquet" not in declaration(client)["duckdb"]
            trigger.unlink()
            client.expect(
                None,
                session="candidate",
                control="restart",
                requirements={"action": "set", "duckdb": []},
                r="1 + 1",
            )
            retained = declaration(client)
            assert retained["duckdb"] == [], retained
            return client.finish()


@requires(R, POSIX, SQL, command("uv"), command("ir"))
@executions(DIRECT)
def test_replacement_uses_its_own_extension_policy(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        preseeded_duckdb_python(root)
        env, _ = r_test_environment()
        profile = root / "startup.R"
        profile.write_text(
            # fmt: r
            code("""
                if (interactive() && file.exists("track-replacement")) {
                  cat(Sys.getpid(), file = "replacement-pids", append = TRUE, sep = "\\n")
                }
                if (interactive() && file.exists("disable-r-duckdb")) {
                  utils::assignInNamespace(
                    "duckdb",
                    function(...) stop("fixture disabled the R connection"),
                    "duckdb"
                  )
                }
                """)
        )
        env["R_PROFILE_USER"] = str(profile)
        extensions = root / "extensions"
        env["MCP_CONSOLE_DUCKDB_EXTENSION_DIRECTORY"] = str(extensions)
        args = execution.serve(
            "-c",
            "cache=host",
            "-c",
            "r.packages=[]",
            "-c",
            "r.resolution=fixed",
            "-c",
            "python=provider/bin/python",
        )
        with McpClient(binary, args, env, root, use_r_startup_files=True) as client:
            client.transcript.append(
                {
                    "scenario": "The replacement switches from a Python DuckDB connection to an R connection.",
                    "fixture": "The R profile makes the first named worker's R DuckDB constructor fail.",
                }
            )
            client.initialize_and_list_tools()
            client.expect("[1] 2\n", r="1 + 1")
            trigger = root / "disable-r-duckdb"
            trigger.touch()
            client.expect(
                None,
                session="candidate",
                python="_console.sql_connection().execute('SELECT 42').fetchall()",
            )
            assert last_tool_text(client).endswith("[(42,)]\n"), client.transcript[-1]
            client.expect(None, session="candidate", control="restart")
            trigger.unlink()
            (root / "track-replacement").touch()
            result = client.send(
                session="candidate",
                requirements={"duckdb": ["fts"]},
                r="file.create('cell-ran')",
            )
            assert result.get("isError") and "r.resolution=fixed" in str(result), result
            assert not (root / "cell-ran").exists()
            assert not list(extensions.rglob("fts.duckdb_extension"))
            assert "fts" not in declaration(client)["duckdb"]
            pids = root / "replacement-pids"
            launched = pids.read_text().splitlines()
            assert len(launched) == 1, launched
            client.expect(
                None,
                session="candidate",
                r="inherits(.console$sql_connection(), 'duckdb_connection')",
            )
            assert last_tool_text(client).endswith("[1] TRUE\n"), client.transcript[-1]
            assert pids.read_text().splitlines() == launched
            return client.finish()


@requires(R, POSIX, SQL, command("uv"), command("ir"))
@executions(DIRECT)
def test_stopped_session_can_replace_its_extensions_with_its_next_cell(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env, _ = r_test_environment()
        env["MCP_CONSOLE_DUCKDB_EXTENSION_DIRECTORY"] = str(root / "extensions")
        profile = root / "startup.R"
        profile.write_text(
            'if (interactive()) cat("start\\n", file = "starts", append = TRUE)\n'
        )
        env["R_PROFILE_USER"] = str(profile)
        args = execution.serve(
            "-c", "cache=host", "-c", "r.packages=[]", "-c", f"python={sys.executable}"
        )
        with McpClient(binary, args, env, root, use_r_startup_files=True) as client:
            client.initialize_and_list_tools()
            client.expect("[1] 2\n", r="1 + 1")
            client.expect("[1] 2\n", session="candidate", r="1 + 1")
            startup = declaration(client)
            assert startup["duckdb"] == ["icu", "json", "sqlite"], startup
            client.expect(None, session="candidate", control="restart")
            starts = root / "starts"
            previous = starts.read_text()
            client.expect(
                None,
                session="candidate",
                requirements={"action": "set", "duckdb": ["json"]},
                sql="SELECT json_array(1, 2) AS payload",
            )
            assert starts.read_text() == previous + "start\n"
            assert declaration(client)["duckdb"] == ["json"]
            result = client.send(
                session="candidate",
                requirements={"action": "reset"},
                r="stop('rejected')",
            )
            assert result.get("isError") and "explicit restart" in str(result), result
            client.expect(None, session="candidate", control="restart")
            client.expect(
                None, session="candidate", requirements={"action": "reset"}, r="2 + 2"
            )
            assert last_tool_text(client).endswith("[1] 4\n"), client.transcript[-1]
            assert starts.read_text() == previous + "start\nstart\n"
            assert declaration(client) == startup
            return client.finish()


@requires(R, POSIX, SQL, command("uv"), command("ir"))
@executions(DIRECT)
def test_stopped_session_replaces_requirements_before_configured_startup(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env, _ = r_test_environment()
        env["MCP_CONSOLE_DUCKDB_EXTENSION_DIRECTORY"] = str(root / "extensions")
        configure(
            root,
            "r",
            # fmt: r
            code(r"""
                cat("start\n", file = "starts", append = TRUE)
                .console$sql_connection(DBI::dbConnect(duckdb::duckdb()))
                """),
        )
        args = execution.serve(
            "-c", "cache=host", "-c", "r.packages=[]", "-c", f"python={sys.executable}"
        )
        with McpClient(binary, args, env, root) as client:
            client.initialize_and_list_tools()
            client.expect("[1] 2\n", r="1 + 1")
            client.expect("[1] 2\n", session="candidate", r="1 + 1")
            client.expect(None, session="candidate", control="restart")
            starts = root / "starts"
            previous = starts.read_text()
            client.expect(
                None,
                session="candidate",
                requirements={"action": "set", "duckdb": ["json"]},
                r="2 + 1",
            )
            assert last_tool_text(client).endswith("[1] 3\n"), client.transcript[-1]
            assert starts.read_text() == previous + "start\n"
            assert declaration(client)["duckdb"] == ["json"]
            return client.finish()


@requires(R, POSIX, SQL, command("uv"), command("ir"))
@executions(DIRECT)
def test_first_replacement_cannot_clear_fixed_extension_defaults(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env, _ = r_test_environment()
        env["MCP_CONSOLE_DUCKDB_EXTENSION_DIRECTORY"] = str(root / "extensions")
        args = execution.serve(
            "-c",
            "cache=host",
            "-c",
            "r.packages=[]",
            "-c",
            "r.resolution=fixed",
            "-c",
            f"python={sys.executable}",
        )
        with McpClient(binary, args, env, root) as client:
            client.initialize_and_list_tools()
            result = client.send(
                session="candidate",
                requirements={"action": "set"},
                r="file.create('cell-ran')",
            )
            assert result.get("isError") and "r.resolution=fixed" in str(result), result
            assert not (root / "cell-ran").exists()
            client.expect("[1] 2\n", session="candidate", r="1 + 1")
            assert declaration(client)["duckdb"] == ["icu", "json", "sqlite"]
            return client.finish()


@requires(R, POSIX, SQL, command("rustc"), command("uv"))
@executions(DIRECT)
def test_default_session_keeps_python_after_an_early_mixed_rejection(
    binary: Path, execution: Execution
) -> Transcript:
    host, _ = r_test_environment()
    with (
        tempfile.TemporaryDirectory() as directory,
        discovery_environment(r_home=Path(host["R_HOME"])) as (env, gate),
    ):
        root = Path(directory)
        env["PATH"] = os.pathsep.join((str(gate.root), host["PATH"]))
        args = execution.serve(
            "-c", "r.resolution=disabled", "-c", "python.managed.packages=[]"
        )
        with McpClient(binary, args, env, root) as client:
            client.transcript.append(
                {
                    "scenario": "The first default-session cell requests a Python addition and a forbidden DuckDB extension.",
                    "fixture": "R discovery waits until the default session has admitted the cell.",
                }
            )
            gate.wait("R discovery started")
            client.initialize_and_list_tools()
            pending = client.start_send(
                requirements={"python": ["six"], "duckdb": ["fts"]},
                python="from pathlib import Path; Path('cell-ran').touch()",
            )
            wait_for_send_admission(client)
            gate.release()
            client.receive(pending)
            result = pending["result"]
            assert result.get("isError") and "r.resolution=disabled" in str(result), (
                result
            )
            assert not (root / "cell-ran").exists()
            client.expect("2\n", python="1 + 1")
            inspected = client.send(requirements={"action": "get"})
            retained = inspected["structuredContent"]["requirements"]
            assert retained["python"] == [] and retained["duckdb"] == [], retained
            return client.finish()
