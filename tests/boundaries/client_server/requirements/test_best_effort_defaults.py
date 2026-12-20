"""Built-in convenience defaults must not block unrelated evaluation."""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.python.test_without_r import environment
from boundaries.client_server.requirements.test_actions import inspect
from boundaries.client_server.requirements.test_r_automatic import fixture_r_libraries
from support.assertions import last_result_text, last_tool_text
from support.client import McpClient
from support.execution import DIRECT, SANDBOXED, Execution, executions
from support.normalization import code, normalize_python_resolution_error
from support.records import Transcript
from support.requirements import POSIX, R, SQL, command, requires
from support.resolvers import (
    ir_requirements,
    ir_run_records,
    preseeded_duckdb_python,
    recording_ir_environment,
    recording_uv_environment,
)
from support.r import installed_r_library, r_test_environment
from boundaries.client_server.sql.test_catalog import extension_failure_environment


@requires(POSIX, R, command("ir"), command("uv"))
@executions(DIRECT)
def test_failed_r_default_preserves_other_defaults_and_explicit_failures(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env, _ = recording_ir_environment(root, fail_requirement="tidyverse")
        with McpClient(
            binary, execution.serve("-c", "cache=host"), env, root
        ) as client:
            client.transcript.append(
                {
                    "scenario": "A built-in R convenience package cannot be installed.",
                    "fixture": "The ir wrapper fails every request containing tidyverse; other preparation uses real ir.",
                }
            )
            client.initialize_and_list_tools()
            accepted = inspect(client)
            result = client.send(
                python="answer = 40; print(answer + 2)",
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert not result.get("isError"), result
            text = last_tool_text(client)
            assert "skipping default R package `tidyverse`" in text, text
            assert "synthetic `ir` failure for tidyverse" in text, text
            assert text.endswith("42\n"), text
            assert "tidyverse" not in accepted["requirements"]["r"], accepted
            assert "ggplot2" in accepted["requirements"]["r"], accepted
            assert "nanoarrow" in accepted["runtime_requirements"]["r"], accepted
            client.expect(
                "R default available\n",
                r="stopifnot(requireNamespace('ggplot2', quietly = TRUE)); cat('R default available\\n')",
            )
            result = client.send(
                requirements={"r": ["tidyverse"]},
                python="answer = 0",
            )
            assert result.get("isError"), result
            assert "synthetic `ir` failure for tidyverse" in last_result_text(client)
            assert inspect(client) == accepted
            client.expect("42\n", python="answer + 2")
            client.send(control="restart")
            assert inspect(client) == accepted
            client.expect("2\n", python="1 + 1")
            client.send(control="restart", requirements={"action": "set"})
            result = client.send(
                control="restart",
                requirements={"action": "reset"},
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert not result.get("isError"), result
            assert "skipping default R package `tidyverse`" in last_tool_text(client)
            assert inspect(client) == accepted
            return client.finish()


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_failed_python_default_preserves_other_defaults_and_explicit_failures(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        tools = root / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        recorded, _ = recording_uv_environment(root, fail_requirement="plotnine")
        (tools / "uv").symlink_to(recorded["RETICULATE_UV"])
        env = environment(tools, inherited=recorded)
        with McpClient(
            binary, execution.serve("-c", "cache=host"), env, root
        ) as client:
            client.transcript.append(
                {
                    "scenario": "A built-in Python convenience package cannot be installed, without R.",
                    "fixture": "The uv wrapper fails every request containing plotnine; other preparation uses real uv.",
                }
            )
            client.initialize_and_list_tools()
            accepted = inspect(client)
            result = client.send(
                python="answer = 40; print(answer + 2)",
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert not result.get("isError"), result
            text = last_tool_text(client)
            assert "skipping default Python package `plotnine`" in text, text
            assert "synthetic uv failure" in text, text
            assert text.endswith("42\n"), text
            result["content"][0]["text"] = normalize_python_resolution_error(text)
            assert accepted["requirements"]["python"] == [
                "numpy",
                "pandas",
                "matplotlib",
                "duckdb",
            ], accepted
            client.expect(
                "Python default available\n",
                python="import numpy; print('Python default available')",
            )
            result = client.send(
                requirements={"python": ["plotnine"]}, python="answer = 0"
            )
            assert result.get("isError"), result
            error = last_result_text(client)
            assert "synthetic uv failure" in error
            resolver_input = json.loads(
                error.split("resolver input:\n", 1)[1].split("\nuv output:", 1)[0]
            )
            assert Path(resolver_input["python"]).is_file(), resolver_input
            result["content"][0]["text"] = normalize_python_resolution_error(
                error, executable=resolver_input["python"]
            )
            assert inspect(client) == accepted
            client.expect("42\n", python="answer + 2")
            client.send(control="restart")
            assert inspect(client) == accepted
            client.expect("2\n", python="1 + 1")
            client.send(control="restart", requirements={"action": "set"})
            result = client.send(
                control="restart",
                requirements={"action": "reset"},
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert not result.get("isError"), result
            text = last_tool_text(client)
            assert "skipping default Python package `plotnine`" in text
            result["content"][0]["text"] = normalize_python_resolution_error(text)
            assert inspect(client) == accepted
            return client.finish()


@requires(POSIX, R, command("ir"), command("uv"))
@executions(DIRECT)
def test_failed_python_default_with_r(binary: Path, execution: Execution) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env, _ = r_test_environment()
        recorded, _ = recording_uv_environment(root, fail_requirement="plotnine")
        env.update(recorded)
        with McpClient(
            binary,
            execution.serve("-c", "cache=host", "-c", "r.packages=[]"),
            env,
            root,
        ) as client:
            client.transcript.append(
                {
                    "scenario": "Python defaults remain optional when R is available.",
                    "fixture": "The uv wrapper rejects plotnine; the R bridge remains required.",
                }
            )
            client.initialize_and_list_tools()
            accepted = inspect(client)
            result = client.send(
                r="1 + 1", timeout_ms=int(client.response_timeout * 1_000)
            )
            assert not result.get("isError"), result
            text = last_tool_text(client)
            assert "skipping default Python package `plotnine`" in text, text
            assert text.endswith("[1] 2\n"), text
            result["content"][0]["text"] = normalize_python_resolution_error(text)
            assert accepted["requirements"]["python"] == [
                "numpy",
                "pandas",
                "matplotlib",
            ]
            client.expect("2\n", python="1 + 1")
            return client.finish()


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_reset_without_configured_duckdb_keeps_live_state(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        tools = root / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        recorded, _ = recording_uv_environment(root)
        (tools / "uv").symlink_to(recorded["RETICULATE_UV"])
        env = environment(tools, inherited=recorded)
        with McpClient(
            binary,
            execution.serve(
                "-c",
                "cache=host",
                "-c",
                "python.managed.packages=[]",
                "-c",
                "python.managed.resolution=fixed",
            ),
            env,
            root,
        ) as client:
            client.initialize_and_list_tools()
            accepted = inspect(client)
            assert accepted["requirements"]["python"] == [], accepted
            assert accepted["requirements"]["duckdb"] == [], accepted
            client.expect("42\n", python="answer = 42; print(answer)")
            client.expect("[prepared]", requirements={"action": "reset"})
            client.expect("42\n", python="answer")
            return client.finish()


@requires(POSIX, R, command("ir"), command("uv"))
@executions(DIRECT)
def test_fixed_r_reset_retries_skipped_defaults(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env, _ = recording_ir_environment(root, fail_requirement="tidyverse")
        with McpClient(
            binary,
            execution.serve(
                "-c",
                "cache=host",
                "-c",
                "r.resolution=fixed",
                "-c",
                "python.managed.packages=[]",
            ),
            env,
            root,
        ) as client:
            client.transcript.append(
                {
                    "scenario": "Fixed R resolution lets reset retry a skipped startup default.",
                    "fixture": "The ir wrapper rejects tidyverse during startup and reset; deliberate add and set remain forbidden.",
                }
            )
            client.initialize_and_list_tools()
            accepted = inspect(client)
            result = client.send(
                r="answer <- 42; cat(answer, '\\n', sep = '')",
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert not result.get("isError"), result
            assert "skipping default R package `tidyverse`" in last_tool_text(client)
            assert "tidyverse" not in accepted["requirements"]["r"], accepted
            for action in ("add", "set"):
                result = client.send(
                    control="restart",
                    requirements={"action": action, "r": ["tidyverse"]},
                    r="answer <- 0",
                )
                assert result.get("isError"), result
                assert "r.resolution=fixed" in last_result_text(client)
            client.expect("42\n", r="cat(answer, '\\n', sep = '')")
            result = client.send(
                control="restart",
                requirements={"action": "reset"},
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert not result.get("isError"), result
            assert "skipping default R package `tidyverse`" in last_tool_text(client)
            assert inspect(client) == accepted
            return client.finish()


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_reset_restores_extensions_after_python_duckdb_default_recovers(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        tools = root / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        recorded, _ = recording_uv_environment(root, fail_requirement="duckdb")
        (tools / "uv").symlink_to(recorded["RETICULATE_UV"])
        env = environment(tools, inherited=recorded)
        with McpClient(
            binary,
            execution.serve(
                "-c", "cache=host", "-c", "python.managed.resolution=fixed"
            ),
            env,
            root,
        ) as client:
            client.transcript.append(
                {
                    "scenario": "Fixed Python resolution lets reset restore the DuckDB default and its extensions after recovery.",
                    "fixture": "The uv wrapper rejects duckdb during startup; its failure marker is removed before plain restart and reset.",
                }
            )
            client.initialize_and_list_tools()
            accepted = inspect(client)
            result = client.send(
                python="answer = 42; print(answer)",
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert not result.get("isError"), result
            text = last_tool_text(client)
            assert "skipping default Python package `duckdb`" in text, text
            assert "synthetic uv failure" in text, text
            assert text.endswith("42\n"), text
            result["content"][0]["text"] = normalize_python_resolution_error(text)
            assert accepted["requirements"]["python"] == [
                "numpy",
                "pandas",
                "matplotlib",
                "plotnine",
            ], accepted
            assert accepted["requirements"]["duckdb"] == [], accepted

            # A first explicit set can match the configured defaults even
            # though preparation omitted DuckDB from the accepted declaration.
            first = client.send(
                session="fresh",
                requirements={
                    "action": "set",
                    "python": [*accepted["requirements"]["python"], "duckdb"],
                    "duckdb": ["icu", "json", "sqlite"],
                },
                python="should_not_run = True",
            )
            assert first["isError"] and "python.managed.resolution=fixed" in str(
                first
            ), first
            first["content"][0]["text"] = normalize_python_resolution_error(
                last_result_text(client)
            )
            client.expect(
                "False\n",
                session="fresh",
                python="print('should_not_run' in globals())",
            )

            for action in ("add", "set"):
                result = client.send(
                    control="restart",
                    requirements={"action": action, "python": ["duckdb"]},
                    python="answer = 0",
                )
                assert result.get("isError"), result
                assert "python.managed.resolution=fixed" in last_result_text(client)
            client.expect("42\n", python="answer")
            Path(recorded["MCP_CONSOLE_TEST_UV_FAILURE_MARKER"]).unlink()
            client.send(control="restart")
            assert inspect(client) == accepted
            client.expect("2\n", python="1 + 1")
            result = client.send(
                control="restart",
                requirements={"action": "reset"},
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert not result.get("isError"), result
            restored = inspect(client)
            assert restored == {
                **accepted,
                "requirements": {
                    **accepted["requirements"],
                    "python": [*accepted["requirements"]["python"], "duckdb"],
                    "duckdb": ["icu", "json", "sqlite"],
                },
            }, restored
            client.expect(
                "sqlite available\n",
                python="import duckdb; duckdb.sql('LOAD sqlite'); print('sqlite available')",
            )
            return client.finish()


@requires(POSIX, R, command("ir"), command("uv"))
@executions(DIRECT)
def test_failed_r_runtime_preparation_keeps_python_and_installed_r_usable(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env, _ = recording_ir_environment(
            root,
            fail_requirement="nanoarrow",
            failure_output="synthetic `ir` failure for nanoarrow\n",
        )
        installed, _ = fixture_r_libraries(env, root, ("consoleambient",))
        env["R_LIBS"] = str(installed)
        with McpClient(
            binary, execution.serve("-c", "cache=host"), env, root
        ) as client:
            client.transcript.append(
                {
                    "scenario": "A fresh named session starts while R package preparation is unavailable.",
                    "fixture": "The ir wrapper rejects nanoarrow in both default and explicit declarations.",
                }
            )
            client.initialize_and_list_tools()
            result = client.send(
                session="mre",
                python="1 + 1",
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert not result.get("isError"), result
            assert last_tool_text(client).splitlines()[-1] == "2", result
            client.expect(
                "[1] TRUE\n",
                session="mre",
                r="retained <- consoleambient::fixture(); retained",
            )
            manifest = client.send(session="mre", requirements={"action": "get"})
            assert not manifest.get("isError"), manifest
            accepted = manifest["structuredContent"]
            assert json.loads(last_tool_text(client)) == accepted
            assert accepted["requirements"]["r"] == [], accepted
            assert accepted["requirements"]["duckdb"] == [], accepted
            result = client.send(
                session="mre",
                requirements={"r": ["nanoarrow"]},
                python="should_be_withheld = True",
            )
            assert result.get("isError"), result
            assert "synthetic `ir` failure for nanoarrow" in last_result_text(client)
            client.expect(
                "False\n", session="mre", python="'should_be_withheld' in globals()"
            )
            # A later R library can prepare packages while the original worker
            # still owns any DuckDB build loaded from its installed libraries.
            Path(env["MCP_CONSOLE_TEST_IR_FAILURE_OUTPUT"]).unlink()
            client.expect("[prepared]", session="mre", requirements={"r": ["jsonlite"]})
            result = client.send(session="mre", requirements={"duckdb": ["sqlite"]})
            assert result.get("isError") and "restart" in last_result_text(client), (
                result
            )
            return client.finish()


@requires(POSIX, R, SQL, command("ir"))
@executions(DIRECT, SANDBOXED)
def test_installed_r_fallback_uses_the_captured_duckdb_directory(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        env, _ = recording_ir_environment(root, fail_requirement="nanoarrow")
        env["R_LIBS"] = str(installed_r_library(env, "duckdb"))
        env["MCP_CONSOLE_DUCKDB_EXTENSION_DIRECTORY"] = str(root / "extensions")
        with McpClient(
            binary,
            execution.serve(
                "-c", "cache=host", "-c", f"python={json.dumps(sys.executable)}"
            ),
            env,
            root,
        ) as client:
            client.initialize_and_list_tools()
            client.expect(
                None,
                session="fallback",
                # fmt: r
                r=code(r"""
                    directory <- DBI::dbGetQuery(
                      .console$sql_connection(),
                      "SELECT current_setting('extension_directory') AS path"
                    )$path
                    identical(directory, file.path(getwd(), "extensions"))
                    """),
            )
            result = last_tool_text(client)
            assert "Using installed R libraries" in result, result
            assert result.endswith("[1] TRUE\n"), result
            denied = client.send(session="fallback", requirements={"duckdb": ["fts"]})
            assert denied.get("isError") and "restart" in last_result_text(client), (
                denied
            )
            return client.finish()


@requires(POSIX, R, command("ir"), command("uv"))
@executions(DIRECT)
def test_first_set_requires_extensions_even_when_it_matches_startup(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env, _ = recording_ir_environment(root, fail_requirement="nanoarrow")
        with McpClient(
            binary,
            execution.serve(
                "-c",
                "cache=host",
                "-c",
                "r.packages=[]",
                "-c",
                "python.managed.packages=[]",
            ),
            env,
            root,
        ) as client:
            client.initialize_and_list_tools()
            result = client.send(
                session="first",
                requirements={"action": "set", "duckdb": ["icu", "json", "sqlite"]},
                python="from pathlib import Path; Path('cell-ran').touch()",
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert not (root / "cell-ran").exists(), result
            assert result.get("isError"), result
            assert "synthetic `ir` failure for nanoarrow" in last_result_text(client)
            client.expect(None, session="first", python="1 + 1")
            assert last_tool_text(client).endswith("2\n")
            return client.finish()


@requires(POSIX, R, SQL, command("ir"), command("uv"))
@executions(DIRECT)
def test_reset_prepares_missing_r_library_for_extensions(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env, record = recording_ir_environment(
            root,
            fail_requirement="nanoarrow",
            failure_output="synthetic `ir` failure for nanoarrow\n",
        )
        with McpClient(
            binary,
            execution.serve(
                "-c",
                "cache=host",
                "-c",
                "r.packages=[]",
                "-c",
                "python.managed.packages=[]",
            ),
            env,
            root,
        ) as client:
            client.initialize_and_list_tools()
            assert inspect(client)["requirements"]["duckdb"] == []
            client.expect(None, python="1 + 1")
            assert last_tool_text(client).endswith("2\n")
            attempts = len(ir_run_records(record))
            Path(env["MCP_CONSOLE_TEST_IR_FAILURE_OUTPUT"]).unlink()
            client.expect(
                None,
                control="restart",
                requirements={"action": "reset"},
                sql="SET autoinstall_known_extensions=false; LOAD sqlite; SELECT 42 AS answer",
            )
            assert "42" in last_tool_text(client)
            retried = ir_run_records(record)[attempts:]
            assert any("nanoarrow" in ir_requirements(run) for run in retried), retried
            assert inspect(client)["requirements"]["duckdb"] == [
                "icu",
                "json",
                "sqlite",
            ]
            return client.finish()


@requires(POSIX, R, command("ir"), command("uv"))
@executions(DIRECT)
def test_configured_r_default_stays_required(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env, _ = recording_ir_environment(root, fail_requirement="tidyverse")
        with McpClient(
            binary,
            execution.serve("-c", "cache=host", "-c", 'r.packages=["tidyverse"]'),
            env,
            root,
        ) as client:
            client.transcript.append(
                {
                    "scenario": "A configured package stays required even when it is a built-in default.",
                    "fixture": "r.packages explicitly requests tidyverse; the ir wrapper rejects it.",
                }
            )
            client.initialize_and_list_tools()
            result = client.send(
                python="raise AssertionError('must not execute')",
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert result.get("isError"), result
            assert "synthetic `ir` failure for tidyverse" in last_result_text(client)
            assert "skipping default" not in last_result_text(client)
            reset = client.send(requirements={"action": "reset"})
            assert reset["isError"] and "synthetic `ir` failure for tidyverse" in str(
                reset
            ), reset
            return client.finish()


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_configured_python_default_stays_required(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        tools = root / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        recorded, _ = recording_uv_environment(root, fail_requirement="plotnine")
        (tools / "uv").symlink_to(recorded["RETICULATE_UV"])
        env = environment(tools, inherited=recorded)
        with McpClient(
            binary,
            execution.serve(
                "-c", "cache=host", "-c", 'python.managed.packages=["plotnine"]'
            ),
            env,
            root,
        ) as client:
            client.transcript.append(
                {
                    "scenario": "A configured Python package stays required even when it is a built-in default.",
                    "fixture": "python.managed.packages explicitly requests plotnine; the uv wrapper rejects it.",
                }
            )
            client.initialize_and_list_tools()
            result = client.send(
                python="raise AssertionError('must not execute')",
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert result.get("isError"), result
            text = last_result_text(client)
            assert "synthetic uv failure" in text and "skipping default" not in text, (
                text
            )
            result["content"][0]["text"] = normalize_python_resolution_error(text)
            return client.finish()


@requires(POSIX, R, command("ir"), command("uv"))
@executions(DIRECT)
def test_failed_default_duckdb_extension_stays_explicitly_required(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env = extension_failure_environment(root)
        env["MCP_CONSOLE_TEST_DUCKDB_FAIL_EXTENSION"] = "sqlite"
        with McpClient(
            binary, execution.serve("-c", "cache=host"), env, root
        ) as client:
            client.transcript.append(
                {
                    "scenario": "A default DuckDB extension cannot be installed.",
                    "fixture": "The selected Rscript wrapper rejects sqlite extension preparation.",
                }
            )
            client.initialize_and_list_tools()
            accepted = inspect(client)
            result = client.send(
                python="answer = 40; print(answer + 2)",
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert not result.get("isError"), result
            text = last_tool_text(client)
            assert "skipping default DuckDB extension `sqlite`" in text, text
            assert "fixture DuckDB extension sqlite is unavailable" in text, text
            assert text.endswith("42\n"), text
            assert accepted["requirements"]["duckdb"] == ["icu", "json"], accepted
            result = client.send(
                requirements={"duckdb": ["sqlite"]}, python="answer = 0"
            )
            assert result.get("isError"), result
            assert "fixture DuckDB extension sqlite is unavailable" in last_result_text(
                client
            )
            assert inspect(client) == accepted
            client.expect("42\n", python="answer + 2")
            return client.finish()


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_failed_python_duckdb_default_stays_explicitly_required(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        provider = preseeded_duckdb_python(root)
        site = next((root / "provider/lib").glob("python*/site-packages"))
        fixture = Path(__file__).resolve().parents[3] / "fixtures/fail_duckdb_python.py"
        (site / "sitecustomize.py").write_text(fixture.read_text())
        tools = root / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        recorded, _ = recording_uv_environment(root)
        recorded["MCP_CONSOLE_TEST_UV_PYTHON"] = str(provider)
        (tools / "uv").symlink_to(recorded["RETICULATE_UV"])
        env = environment(tools, inherited=recorded)
        with McpClient(
            binary, execution.serve("-c", "cache=host"), env, root
        ) as client:
            client.transcript.append(
                {
                    "scenario": "A default extension fails in a Python-only session.",
                    "fixture": "uv selects a seeded DuckDB environment whose sitecustomize fixture rejects sqlite only in extension preparation.",
                }
            )
            client.initialize_and_list_tools()
            accepted = inspect(client)
            result = client.send(
                python="answer = 40; print(answer + 2)",
                timeout_ms=int(client.response_timeout * 1_000),
            )
            assert not result.get("isError"), result
            text = last_tool_text(client)
            assert "skipping default DuckDB extension `sqlite`" in text, text
            assert "fixture DuckDB extension sqlite is unavailable" in text, text
            assert text.endswith("42\n"), text
            assert accepted["requirements"]["duckdb"] == ["icu", "json"], accepted
            result = client.send(
                requirements={"duckdb": ["sqlite"]}, python="answer = 0"
            )
            assert result.get("isError"), result
            assert "fixture DuckDB extension sqlite is unavailable" in last_result_text(
                client
            )
            assert inspect(client) == accepted
            client.expect("42\n", python="answer + 2")
            return client.finish()
