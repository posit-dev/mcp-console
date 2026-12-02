import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.sql.test_connections import r_without_duckdb
from support.assertions import last_result_text
from support.client import McpClient
from support.execution import DIRECT, Execution, executions
from support.normalization import code
from support.r import (
    installed_r_duckdb_library,
    r_duckdb_snapshot_environment,
    r_duckdb_view_environment,
)
from support.records import Transcript
from support.requirements import POSIX, R, SQL, command, requires
from support.resolvers import recording_ir_environment


@requires(POSIX, R, SQL, command("ir"), command("uv"))
@executions(DIRECT)
def test_checks_the_installed_r_catalog_before_installing_extensions(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env, _ = recording_ir_environment(
            root,
            fail_requirement="nanoarrow",
            failure_output="fixture ir unavailable\n",
        )
        env["R_LIBS"] = str(installed_r_duckdb_library(r_duckdb_view_environment()))
        env["IR_EXCLUDE_NEWER"] = r_duckdb_snapshot_environment()["IR_EXCLUDE_NEWER"]
        extensions = root / "extensions"
        env["MCP_CONSOLE_DUCKDB_EXTENSION_DIRECTORY"] = str(extensions)
        with McpClient(
            binary, execution.serve("-c", "cache=host"), env, root
        ) as client:
            client.initialize_and_list_tools()
            client.expect(
                None,
                # fmt: r
                r=code("""
                    con <- .console$sql_connection()
                    stopifnot(DBI::dbGetQuery(con, "PRAGMA version")$library_version == "v2.0.0")
                    """),
            )
            Path(env["MCP_CONSOLE_TEST_IR_FAILURE_OUTPUT"]).unlink()
            result = client.send(requirements={"duckdb": ["fts"]}, r="ran <- TRUE")
            assert result.get("isError"), result
            assert "does not match" in last_result_text(client), result
            assert "restart" in last_result_text(client), result
            assert not list(extensions.rglob("fts.duckdb_extension"))
            client.expect(
                "[1] TRUE\n",
                r="!exists('ran') && identical(con, .console$sql_connection())",
            )
            return client.finish()


@requires(POSIX, R, SQL, command("uv"))
@executions(DIRECT)
def test_checks_the_managed_python_installer_against_the_running_catalog(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env = r_duckdb_snapshot_environment()
        r_without_duckdb(root, env)
        overlay = root / "overlay"
        subprocess.run(
            [
                shutil.which("uv"),
                "pip",
                "install",
                "--python",
                "3.14",
                "--target",
                overlay,
                "duckdb==1.5.6",
            ],
            check=True,
            capture_output=True,
        )
        env["RETICULATE_PYTHONPATH"] = str(overlay)
        extensions = root / "extensions"
        env["MCP_CONSOLE_DUCKDB_EXTENSION_DIRECTORY"] = str(extensions)
        with McpClient(
            binary,
            execution.serve(
                "-c",
                "cache=host",
                "-c",
                "r.resolution=disabled",
                "-c",
                'python.managed.packages=["duckdb==2.0.0"]',
                "-c",
                'python.managed.version="3.14"',
            ),
            env,
            root,
        ) as client:
            client.initialize_and_list_tools()
            mismatch = (
                "DuckDB extension installer (v2.0.0) does not match the running "
                "Python SQL provider (v1.5.6); restart with compatible requirements"
            )
            skipped = [
                f"skipping default DuckDB extension `{name}`: DuckDB extension "
                f"resolution failed with exit status: 1: {mismatch}"
                for name in ("icu", "json", "sqlite")
            ]
            client.expect(
                "\n".join([*skipped, "v1.5.6", ""]),
                # fmt: python
                python=code("""
                    con = _console.sql_connection()
                    print(con.execute("PRAGMA version").fetchone()[0])
                    """),
            )
            for requirements in (
                {"duckdb": ["fts"]},
                {"python": ["six"], "duckdb": ["fts"]},
            ):
                result = client.send(requirements=requirements, python="ran = True")
                assert result.get("isError"), result
                assert "does not match" in last_result_text(client), result
                assert not list(extensions.rglob("fts.duckdb_extension"))
                client.expect(
                    "True\n",
                    python="'ran' not in globals() and con is _console.sql_connection()",
                )
            result = client.send(requirements={"action": "get"})
            assert "fts" not in result["structuredContent"]["requirements"]["duckdb"]
            assert "six" not in result["structuredContent"]["requirements"]["python"]
            # The next worker will use the managed package itself.
            overlay.rename(root / "old-overlay")
            client.expect(
                None,
                control="restart",
                requirements={
                    "action": "set",
                    "python": ["duckdb==2.0.0", "six"],
                    "duckdb": ["fts"],
                },
                # fmt: python
                python=code("""
                    con = _console.sql_connection()
                    assert con.execute("PRAGMA version").fetchone()[0] == "v2.0.0"
                    con.execute("SET autoinstall_known_extensions = false; LOAD fts")
                    print("loaded fts after restart")
                    """),
            )
            assert list(extensions.glob("v2.0.0/*/fts.duckdb_extension"))
            return client.finish()
