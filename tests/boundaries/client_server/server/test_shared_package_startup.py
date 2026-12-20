#!/usr/bin/env -S uv run --script
"""Reuse of completed package preparation through the public server."""

import json
import os
import signal
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.requirements.test_resolution_policy import (
    configured_python_environment,
)
from support.checkpoints import wait_for_path
from support.client import McpClient
from support.execution import DIRECT, SANDBOXED, Execution, executions
from support.native import LOADER_VARIABLE, build_interposer
from support.processes import capture_process_identity
from support.python import isolated_python
from support.records import Transcript
from support.requirements import (
    NATIVE_FIXTURES,
    POSIX,
    PROCESS_EVENTS,
    R,
    command,
    requires,
)
from support.resolvers import (
    ir_requirements,
    ir_run_records,
    local_resolver_owner,
    recording_ir_environment,
    recording_uv_environment,
    uv_tool_run_requirements,
)
from support.suites import run_this_suite


@requires(POSIX, command("uv"))
@executions(DIRECT, SANDBOXED)
def test_reuses_prepared_python_when_uv_becomes_unavailable(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        fixture, log = recording_uv_environment(root, fail_requirement="packaging")
        failure = Path(fixture["MCP_CONSOLE_TEST_UV_FAILURE_MARKER"])
        failure.unlink()
        env = configured_python_environment(root, fixture)
        with McpClient(binary, execution.serve(), env, root) as client:
            client.initialize_and_list_tools()
            client.expect("2\n", python="import packaging; x = 2; x")
            failure.touch()
            client.expect(
                "42\n",
                session="alpha",
                python="import packaging; assert 'x' not in globals(); 6 * 7",
            )
            assert uv_tool_run_requirements(log) == [["packaging"]]
            return client.finish()


@requires(NATIVE_FIXTURES, PROCESS_EVENTS, command("uv"))
def test_reuse_preserves_failed_resolver_barrier(binary: Path) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        fixture, _ = recording_uv_environment(root, fail_requirement="packaging")
        env = configured_python_environment(root, fixture)
        env[LOADER_VARIABLE] = str(
            build_interposer(root, "preparation_reap_interposer")
        )
        env.update(
            MCP_CONSOLE_TEST_REAP_PID=str(root / "resolver-pid"),
            MCP_CONSOLE_TEST_REAP_DONE=str(root / "reaped"),
            MCP_CONSOLE_TEST_REAP_CORRUPT="1",
        )
        with McpClient(binary, DIRECT.serve(), env, root) as client:
            client.initialize_and_list_tools()
            failed = client.send(python="x = 1")
            assert failed["isError"] and "synthetic uv failure" in str(failed), failed
            # Lose the default session's resolver while its packages are pending.
            owner = local_resolver_owner(
                capture_process_identity(client.process.pid), binary
            )
            (root / "resolver-pid").write_text(str(owner[0]))
            os.kill(owner[0], signal.SIGKILL)
            wait_for_path(root / "reaped", "failed resolver reaped", client=client)

            Path(fixture["MCP_CONSOLE_TEST_UV_FAILURE_MARKER"]).unlink()
            client.expect("42\n", session="other", python="6 * 7")
            retry = client.send(requirements={"action": "reset"})
            assert retry["isError"] and "retirement is unconfirmed" in str(retry), retry
            state = client.send(requirements={"action": "get"})
            assert not state["structuredContent"]["prepared"], state
            transcript, stderr = client.finish_with_standard_error(
                expected_exit_status=1
            )
            assert "resolver input closed" in stderr, stderr
            return transcript


@requires(POSIX, R, command("ir"))
@executions(DIRECT)
def test_retries_r_after_installed_library_fallback(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        env, _ = recording_ir_environment(
            root,
            fail_requirement="nanoarrow",
            failure_output="fixture R resolver unavailable\n",
        )
        with McpClient(
            binary,
            execution.serve(
                "-c", "cache=host", "-c", "languages=[r]", "-c", "r.packages=[]"
            ),
            env,
            root,
        ) as client:
            client.initialize_and_list_tools()
            # Both named sessions must reuse the same completed discovery.
            state = client.send(requirements={"action": "get"})
            assert not state["structuredContent"]["prepared"], state
            # Even an empty declaration needs the managed runtime packages.
            request = {"requirements": {"action": "set"}, "r": "1 + 1"}
            result = client.expect(None, session="first", **request)
            assert "Using installed R libraries" in result["content"][0]["text"], result
            Path(env["MCP_CONSOLE_TEST_IR_FAILURE_OUTPUT"]).unlink()
            client.expect("[1] 2\n", session="second", **request)
            state = client.send(session="second", requirements={"action": "get"})
            assert state["structuredContent"]["prepared"], state
            return client.finish()


@requires(POSIX, R, command("ir"))
@executions(DIRECT, SANDBOXED)
def test_reuses_startup_r_packages_after_session_additions(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        env, record = recording_ir_environment(root)
        python, _ = isolated_python(root)
        arguments = execution.serve(
            "-c",
            "cache=host",
            "-c",
            "r.packages=[]",
            "-c",
            f"python={json.dumps(str(python))}",
        )
        with McpClient(binary, arguments, env, root) as client:
            client.initialize_and_list_tools()
            client.expect("2\n", python="1 + 1")
            for name in ("alpha", "beta"):
                client.expect(
                    "42\n", session=name, requirements={"r": ["praise"]}, python="6 * 7"
                )
                state = client.send(session=name, requirements={"action": "get"})
                assert state["structuredContent"]["requirements"]["r"] == ["praise"]
                client.expect(
                    "[1] TRUE\n",
                    session=name,
                    requirements={"r": ["zeallot"]},
                    r='print(requireNamespace("zeallot", quietly = TRUE))',
                )
            # An explicitly required extension has a different startup policy
            # even when it also appears in Console's best-effort defaults.
            client.expect(
                "42\n",
                session="gamma",
                requirements={"r": ["praise"], "duckdb": ["sqlite"]},
                python="6 * 7",
            )
            runs = [set(ir_requirements(run)) for run in ir_run_records(record)]
            baseline = runs[0]
            assert runs == [
                baseline,
                baseline | {"praise"},
                baseline | {"praise", "zeallot"},
                baseline | {"praise", "zeallot"},
                baseline | {"praise"},
            ]
            return client.finish()


if __name__ == "__main__":
    run_this_suite(__file__)
