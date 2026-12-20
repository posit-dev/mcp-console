#!/usr/bin/env -S uv run --script

import os
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from support.assertions import last_tool_text, last_result_text
from support.allocations import AllocationProfile
from support.checkpoints import FifoCheckpoint, wait_for_worker_file
from support.client import McpClient
from support.events import Events
from support.execution import DIRECT, SANDBOXED, Execution, executions
from support.native import LOADER_VARIABLE, build_interposer
from support.normalization import code
from support.processes import (
    capture_process_identity,
    host_process_id,
    process_exists,
    kill_processes,
    live_processes,
)
from support.progress import without_elapsed
from support.records import Transcript
from support.requirements import NATIVE_FIXTURES, PROCESS_EVENTS, requires
from support.suites import run_this_suite


MEMORY_BANNER = (
    "[Session stopped by the memory guard: worker process tree used 950 MiB, "
    "exceeding 90% of host RAM (1024 MiB). Session objects were lost. "
    "Use a smaller dataset or process it in chunks before trying again.]"
)


def memory_case(
    binary: Path, execution: Execution, *, active: bool, named: bool = False
) -> Transcript:
    session = {"session": "alpha"} if named else {}
    fixtures = Path(__file__).resolve().parents[3] / "fixtures"
    with tempfile.TemporaryDirectory() as directory, Events() as events:
        root = Path(directory)
        environment = {
            **os.environ,
            "TMPDIR": directory,
            "MCP_CONSOLE_TEST_ZOD_PYTHON_CELLS": str(root / "cells.jsonl"),
            "MCP_CONSOLE_TEST_MEMORY_ROOT": directory,
            LOADER_VARIABLE: str(build_interposer(root, "worker_memory")),
        }
        identities = []
        try:
            writable_root = (
                ("--writable-root", directory) if execution == SANDBOXED else ()
            )
            with (
                closing(FifoCheckpoint.create(root / "sampled")) as sampled,
                closing(AllocationProfile(root)) as allocations,
                McpClient(
                    binary,
                    execution.serve(
                        "--worker",
                        str(fixtures / "zod"),
                        "-c",
                        "sessions.max=2",
                        *writable_root,
                    ),
                    {
                        **environment,
                        **allocations.environment,
                        LOADER_VARIABLE: environment[LOADER_VARIABLE]
                        + ":"
                        + allocations.environment[LOADER_VARIABLE],
                    },
                ) as client,
            ):
                client.transcript.append(
                    {
                        "scenario": (
                            "The memory guard stops an active worker whose children together exceed the limit."
                            if active
                            else "The memory guard stops an idle worker before the next client call."
                        ),
                        "fixture": (
                            "A custom worker executes Python. Native host observations report "
                            "1024 MiB of RAM and host-controlled resident memory in "
                            + ("17 children. " if active else "one selected process. ")
                            + "The failing sample is 950 MiB. No large allocation is made."
                            + (
                                " A second named session must start before the error is collected."
                                if named
                                else ""
                                if active
                                else " The first two samples report 900 MiB."
                            )
                        ),
                    }
                )
                client.initialize_and_list_tools()
                client.send(
                    **session,
                    # fmt: python
                    python=code("""
                        import os
                        import subprocess
                        import sys
                        import tempfile
                        from pathlib import Path

                        session_marker = "original session"
                        print(os.getpid())
                        """),
                )
                worker = host_process_id(
                    int(last_tool_text(client)), client.process.pid
                )
                client.transcript[-1]["result"]["content"][0]["text"] = "<worker pid>\n"
                targets = [(worker, 950)]
                if not active and not named:
                    allocations.start()
                    (root / "target").write_text(f"{worker} 900", encoding="utf-8")
                    sampled.wait(
                        "first below-limit memory sample", timeout=15, client=client
                    )
                    # The next sample establishes that the preceding scan finished
                    # without terminating the worker. No sleep orders this check.
                    sampled.wait(
                        "second below-limit memory sample", timeout=15, client=client
                    )
                    # The first full scan must fit the existing recovery
                    # allocation budget regardless of unrelated host processes.
                    _, largest = allocations.stop()
                    assert largest <= 64 * 1024, largest
                    client.send(python='assert session_marker == "original session"')
                    assert last_tool_text(client) == "[done]"
                if active:
                    client.send(
                        # fmt: python
                        python=code("""
                            children = [
                                subprocess.Popen(
                                    [sys.executable, "-c", "import signal; signal.pause()"],
                                    stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                )
                                for _ in range(17)
                            ]
                            print(*(child.pid for child in children))
                            """),
                    )
                    descendants = [
                        host_process_id(int(pid), client.process.pid)
                        for pid in last_tool_text(client).split()
                    ]
                    identities = [capture_process_identity(pid) for pid in descendants]
                    assert len(set(descendants)) == 17, descendants
                    # All 17 children are needed: any 16 total at most 896 MiB,
                    # below 90% of 1024 MiB regardless of enumeration order.
                    targets = list(zip(descendants, [56] * 16 + [54], strict=True))
                    client.transcript[-1]["result"]["content"][0]["text"] = (
                        "<child pids>\n"
                    )
                    client.send(
                        # fmt: python
                        python=code("""
                            Path(tempfile.gettempdir(), "memory-cell-running").touch()
                            os.read(0, 1)
                            raise AssertionError("blocked cell resumed")
                            """),
                        timeout_ms=0,
                    )
                    assert without_elapsed(last_tool_text(client)) == (
                        "\n[running; poll with an empty send]"
                    )
                    wait_for_worker_file(root, "memory-cell-running", client)
                events.watch_process(worker)
                (root / "next-target").write_text(
                    "".join(f"{pid} {resident_mib}\n" for pid, resident_mib in targets),
                    encoding="utf-8",
                )
                (root / "next-target").replace(root / "target")
                assert events.wait(15) == {worker}, (
                    "memory guard did not stop the worker without a client poll"
                )
                assert client.process.poll() is None, "memory guard stopped the server"
                if named:
                    # Only admission of beta proves that alpha released its slot.
                    start = len(client.transcript)
                    deadline = client.response_deadline()
                    while True:
                        result = client.send(session="beta", python="print(42)")
                        if not result["isError"]:
                            break
                        assert (
                            "session limit reached (sessions.max = 2)"
                            in last_result_text(client)
                        ), result
                        assert time.monotonic() < deadline, result
                    assert last_tool_text(client) == "42\n"
                    del client.transcript[start:-1]
                    result = client.send(session="alpha", control="restart")
                    assert result["isError"] and MEMORY_BANNER in last_result_text(
                        client
                    ), result
                    return client.finish()
                result = client.send()
                expected = (
                    f"{MEMORY_BANNER}\n"
                    "[worker terminated by signal 9]\n"
                    "[worker stopped: in-memory state lost]"
                )
                if active:
                    expected += "\n[starting new worker]\n[idle]"
                assert result == {
                    "content": [
                        {
                            "type": "text",
                            "text": expected,
                        }
                    ],
                    "isError": True,
                }, result
                assert not process_exists(worker), (
                    "memory guard left the old worker alive"
                )
                survivors = live_processes(identities)
                assert not survivors, (
                    f"memory guard left the worker's children alive: {survivors}"
                )
                identities.clear()
                client.send(
                    # fmt: python
                    python=code("""
                        assert "session_marker" not in globals()
                        print("replacement ready")
                        """),
                )
                assert last_tool_text(client) == (
                    "replacement ready\n"
                    if active
                    else "[starting new worker]\nreplacement ready\n"
                )
                return client.finish()
        finally:
            kill_processes(identities)


@requires(NATIVE_FIXTURES, PROCESS_EVENTS)
@executions(SANDBOXED)
def test_stops_active_worker_for_descendant_memory(
    binary: Path, execution: Execution
) -> Transcript:
    return memory_case(binary, execution, active=True)


@requires(NATIVE_FIXTURES, PROCESS_EVENTS)
@executions(DIRECT, SANDBOXED)
def test_stops_idle_worker_and_retains_reason(
    binary: Path, execution: Execution
) -> Transcript:
    return memory_case(binary, execution, active=False)


@requires(NATIVE_FIXTURES, PROCESS_EVENTS)
@executions(DIRECT)
def test_idle_limit_releases_named_capacity_before_poll(
    binary: Path, execution: Execution
) -> Transcript:
    return memory_case(binary, execution, active=False, named=True)


@requires(NATIVE_FIXTURES, PROCESS_EVENTS)
@executions(DIRECT)
def test_limit_cancels_automatic_resolution(
    binary: Path, execution: Execution
) -> Transcript:
    from boundaries.client_server.python.test_without_r import (
        preparation_directory,
        preparation_environment,
    )
    from support.installation import installed_console

    with preparation_directory() as directory, Events() as events:
        root = Path(directory)
        env = preparation_environment(root, with_r=False)
        env["MCP_CONSOLE_TEST_MEMORY_ROOT"] = directory
        env[LOADER_VARIABLE] = str(build_interposer(root, "worker_memory"))
        os.mkfifo(root / "alive")
        with (
            closing(FifoCheckpoint.create(root / "sampled")),
            closing(FifoCheckpoint.create(root / "started")) as started,
            os.fdopen(
                os.open(root / "alive", os.O_RDONLY | os.O_NONBLOCK), "rb", buffering=0
            ) as alive,
            McpClient(
                installed_console(binary),
                execution.serve(
                    "-c", "python.managed.resolution=implicit", "-c", "cache=host"
                ),
                env,
            ) as client,
        ):
            client.initialize_and_list_tools()
            client.send(python="import os; print(os.getpid())")
            pid = int(last_tool_text(client))
            client.transcript[-1]["result"]["content"][0]["text"] = "<worker pid>\n"
            events.watch_process(pid)
            (root / "mode").write_text("interrupt")
            pending = client.start_send(python="import yaml12", timeout_ms=30000)
            started.wait("automatic resolver entered", timeout=client.response_timeout)
            assert alive.read(1) == b"1"
            (root / "target").write_text(f"{pid} 950")
            assert events.wait(15) == {pid}
            client.receive(pending)
            result = pending["result"]
            assert result["isError"] and MEMORY_BANNER in last_result_text(client), (
                result
            )
            assert alive.read(1) == b""
            return client.finish()


@requires(NATIVE_FIXTURES)
@executions(DIRECT)
def test_memory_retirement_drains_output(
    binary: Path, execution: Execution
) -> Transcript:
    relay = (
        Path(__file__).resolve().parents[3]
        / "fixtures/server_relay/memory_retirement.py"
    )
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env = {
            **os.environ,
            "TMPDIR": directory,
            "MCP_CONSOLE_TEST_MEMORY_ROOT": directory,
            LOADER_VARIABLE: str(build_interposer(root, "worker_memory")),
        }
        with (
            closing(FifoCheckpoint.create(root / "sampled")),
            McpClient(
                binary,
                execution.serve("--worker", str(binary), "--relay", str(relay)),
                env,
            ) as client,
        ):
            client.initialize_and_list_tools()
            result = client.send(r="42", timeout_ms=30000)
            assert result["isError"] and last_result_text(client).startswith(
                "last output\n" + MEMORY_BANNER
            ), result
            return client.finish()


if __name__ == "__main__":
    run_this_suite(__file__)
