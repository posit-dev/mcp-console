#!/usr/bin/env -S uv run --script

import json
import os
import signal
import sys
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server._harness import wait_for_stopped_process
from boundaries.client_server.server.test_session_startup import cancel_pending_send
from support.assertions import last_result_text, last_tool_text
from support.checkpoints import FifoCheckpoint
from support.client import McpClient
from support.discovery import discovery_environment
from support.events import Events
from support.execution import DIRECT, Execution
from support.normalization import (
    code,
    normalize_recording,
)
from support.processes import capture_process_identity, live_processes, signal_process
from support.progress import phase_progress
from support.python import isolated_python
from support.r import r_test_environment
from support.records import Transcript
from support.requirements import (
    POSIX,
    PROCESS_EVENTS,
    R,
    command,
    requires,
)
from support.resolvers import (
    local_resolver_owner,
    recording_ir_environment,
)
from support.suites import run_this_suite


def startup_arguments(
    execution: Execution, python: Path, *extra: str
) -> tuple[str, ...]:
    return execution.serve(
        "-c",
        "cache=host",
        "-c",
        "r.packages=[]",
        "-c",
        f"python={json.dumps(str(python))}",
        *extra,
    )


@requires(POSIX, PROCESS_EVENTS, R, command("ir"), command("rustc"))
def test_eof_retires_stalled_discovery_capture(binary: Path) -> Transcript:
    r, _ = r_test_environment()
    with discovery_environment(r_home=Path(r["R_HOME"])) as (probe, discovery):
        root = discovery.root
        env, _ = recording_ir_environment(root)
        env.pop("R_HOME")
        env["PATH"] = os.pathsep.join((probe["PATH"], env["PATH"]))
        with (
            closing(FifoCheckpoint.create(root / "resolver-started")) as started,
            closing(FifoCheckpoint.create(root / "resolver-release")) as release,
        ):
            # A separate resolver inspects Python before discovery captures
            # the original resolver.
            python, site = isolated_python(root)
            (site / "sitecustomize.py").write_text(
                # fmt: python
                code(f"""
                    import sys
                    if sys.argv[0] == "-c":
                        with open({str(started.path)!r}, "wb", buffering=0) as gate:
                            gate.write(b"1")
                        with open({str(release.path)!r}, "rb", buffering=0) as gate:
                            assert gate.read(1) == b"1"
                    """)
            )
            with McpClient(
                binary, startup_arguments(DIRECT, python), env, root
            ) as client:
                client.initialize_and_list_tools()
                discovery.wait("session resolver is discovering R")
                server = capture_process_identity(client.process.pid)
                local = local_resolver_owner(server, binary)
                discovery.release()
                started.wait(
                    "Python inspection is active before discovery capture",
                    client=client,
                )
                auxiliary = local_resolver_owner(server, binary, exclude=local)
                assert signal_process(local, signal.SIGSTOP)
                try:
                    wait_for_stopped_process(
                        local[0], os.getpgid(local[0]), client, "session resolver"
                    )
                    with Events() as events:
                        events.watch_process(auxiliary[0])
                        release.release()
                        assert events.wait(15) == {auxiliary[0]}, (
                            "auxiliary resolver did not retire"
                        )
                    # After the inspection peer exits, only Capture can report
                    # dependency preparation on the stopped discovery peer.
                    first = len(client.transcript)
                    deadline = client.response_deadline()
                    while True:
                        client.send(requirements={"action": "get"}, timeout_ms=0)
                        observed = last_tool_text(client)
                        if phase_progress(observed) == "dependency preparation":
                            break
                        assert (
                            "worker starting" in observed
                            and time.monotonic() < deadline
                        ), observed
                    client.transcript[first:] = client.transcript[-1:]
                    client.stdin.close()
                    client.process.wait(timeout=15)
                finally:
                    if live_processes([local]):
                        signal_process(local, signal.SIGCONT)
                transcript, errors = client.finish_with_standard_error(
                    expected_exit_status=1
                )
                assert (
                    "local resolver setup or retirement deadline exceeded" in errors
                ), errors
                assert not live_processes([local, auxiliary])
                return normalize_recording(transcript, root) + [
                    {"stderr": errors, "session_resolver_retired": True}
                ]


@requires(POSIX, R, command("ir"), command("rustc"))
def test_named_retries_preserve_the_default_cell_failure(binary: Path) -> Transcript:
    r, _ = r_test_environment()
    with discovery_environment() as (probe, discovery):
        root = discovery.root
        env, _ = recording_ir_environment(root, fail_requirement="praise")
        env.pop("R_HOME")
        env["PATH"] = os.pathsep.join((probe["PATH"], env["PATH"]))
        env["RETICULATE_PYTHON"] = sys.executable
        arguments = DIRECT.serve("-c", "cache=host", "-c", 'r.packages=["praise"]')
        with McpClient(binary, arguments, env, root) as client:
            client.initialize_and_list_tools()
            discovery.wait("default is discovering R")
            pending = client.send(python="rejected = True", timeout_ms=0)
            assert not pending["isError"] and "running" in str(pending), pending
            discovery.release()
            original = client.send(session="alpha", python="rejected = True")
            assert original["isError"] and "fixture R discovery failed" in str(original)

            # Neither inspection nor a failed reset can collect the first cell.
            (root / "failure").write_text("second discovery failed")
            retry = client.send(session="alpha", control="restart")
            assert retry["isError"] and "second discovery failed" in str(retry), retry
            for action in ("get", "reset"):
                observed = client.send(requirements={"action": action})
                assert observed == retry, observed

            # The repair succeeds, but the default package declaration will fail.
            (root / "r-home").write_text(r["R_HOME"], encoding="utf-8")
            client.expect(
                "[runtime discovery retried]\n42\n[done]",
                session="alpha",
                control="restart",
                requirements={"action": "set", "r": []},
                python="6 * 7",
            )
            inspected = client.send(requirements={"action": "get"})
            assert inspected["structuredContent"]["prepared"] is False, inspected
            previous = client.send(session="default")
            assert previous == original, previous
            new = client.send(python="rejected = True")
            assert new["isError"] and "synthetic `ir` failure for praise" in str(new), (
                new
            )
            client.expect(
                "False\n",
                requirements={"action": "set", "r": []},
                python="'rejected' in globals()",
            )
            return normalize_recording(client.finish(), root)


@requires(POSIX, PROCESS_EVENTS, R, command("ir"), command("rustc"))
def test_cancelled_restart_after_detaching_from_discovery(binary: Path) -> Transcript:
    r, _ = r_test_environment()
    with discovery_environment(r_home=Path(r["R_HOME"])) as (probe, discovery):
        root = discovery.root
        env, _ = recording_ir_environment(root)
        env.pop("R_HOME")
        env["PATH"] = os.pathsep.join((probe["PATH"], env["PATH"]))
        env["RETICULATE_PYTHON"] = sys.executable
        with (
            closing(FifoCheckpoint.create(root / "ir-started")) as started,
            closing(FifoCheckpoint.create(root / "ir-release")) as release,
        ):
            env.update(
                MCP_CONSOLE_TEST_IR_BLOCK_REQUIREMENT="praise",
                MCP_CONSOLE_TEST_IR_STARTED=str(started.path),
                MCP_CONSOLE_TEST_IR_RELEASE=str(release.path),
            )
            arguments = DIRECT.serve("-c", "cache=host", "-c", 'r.packages=["praise"]')
            with McpClient(binary, arguments, env, root) as client:
                client.initialize_and_list_tools()
                discovery.wait("default is discovering R")
                client.send(
                    session="alpha",
                    requirements={"action": "set", "r": []},
                    python="42",
                    timeout_ms=0,
                )
                try:
                    # Default has no cell to report its interrupted wait.
                    interrupted = client.send(session="default", control="interrupt")
                    assert interrupted["isError"], interrupted
                    assert last_result_text(client) == "worker startup interrupted"
                finally:
                    discovery.release()
                client.expect("42\n", session="alpha")
                pending = client.start_send(
                    control="restart", python="cancelled_cell = True"
                )
                try:
                    started.wait(
                        "default is preparing packages after rejoining", client=client
                    )
                    cancel_pending_send(client, root, pending["id"])
                finally:
                    release.release()
                client.expect("False\n", python="'cancelled_cell' in globals()")
                return normalize_recording(client.finish(), root)


if __name__ == "__main__":
    run_this_suite(__file__)
