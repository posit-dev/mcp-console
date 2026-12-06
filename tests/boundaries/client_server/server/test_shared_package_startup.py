#!/usr/bin/env -S uv run --script

import json
import os
import signal
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server._harness import wait_for_stopped_process
from boundaries.client_server.integrations.test_control import ControlClient
from boundaries.client_server.python.test_without_r import environment as without_r
from boundaries.client_server.recording.test_boundaries import await_event
from support.assertions import last_tool_text
from support.checkpoints import FifoCheckpoint
from support.client import McpClient
from support.discovery import discovery_environment
from support.events import Events
from support.execution import DIRECT, SANDBOXED, Execution, executions
from support.native import LOADER_VARIABLE, build_interposer
from support.normalization import (
    code,
    normalize_python_resolution_error,
    normalize_recording,
)
from support.processes import capture_process_identity, live_processes, signal_process
from support.progress import RUNNING, phase_progress, without_elapsed
from support.python import isolated_python, write_test_wheel
from support.r import r_test_environment
from support.records import Transcript, TranscriptWithCompanions
from support.requirements import (
    NATIVE_FIXTURES,
    POSIX,
    PROCESS_EVENTS,
    R,
    command,
    requires,
)
from support.resolvers import (
    checkpoint_uv_environment,
    ir_requirements,
    ir_run_records,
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


@requires(POSIX, R, command("ir"))
@executions(DIRECT, SANDBOXED)
def test_reuses_prepared_startup_after_session_addition(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        environment, record = recording_ir_environment(root)
        python, site = isolated_python(root)
        probes = root / "probes"
        probes.mkdir()
        inspections = probes / "python-inspections"
        (site / "sitecustomize.py").write_text(
            # fmt: python
            code(f"""
                import sys

                if sys.argv[0] == "-c" and sys.flags.isolated:
                    with open({str(inspections)!r}, "ab") as record:
                        record.write(b"1")
                """)
        )
        # Explicit Python inspection uses worker permissions even during discovery.
        writable = ("--writable-root", str(probes)) if execution == SANDBOXED else ()
        with McpClient(
            binary, startup_arguments(execution, python, *writable), environment, root
        ) as client:
            client.initialize_and_list_tools()
            client.expect("2\n", python="1 + 1")
            baseline = ir_run_records(record)
            assert len(baseline) == 1, baseline
            assert inspections.read_bytes() == b"1"
            initial = client.send(requirements={"action": "get"})["structuredContent"]
            client.expect("[prepared]", requirements={"r": ["praise"]})
            updated = ir_run_records(record)
            assert len(updated) == 2 and "praise" in ir_requirements(updated[-1]), (
                updated
            )

            client.expect("42\n", session="alpha", python="6 * 7")
            assert (
                client.send(session="alpha", requirements={"action": "get"})[
                    "structuredContent"
                ]
                == initial
            )
            assert ir_run_records(record) == updated, [
                ir_requirements(run) for run in ir_run_records(record)
            ]
            client.expect(
                "[1] TRUE\n",
                session="alpha",
                requirements={"r": ["zeallot"]},
                r='print(requireNamespace("zeallot", quietly = TRUE))',
            )
            runs = ir_run_records(record)
            assert len(runs) == len(updated) + 1, runs
            assert set(ir_requirements(runs[-1])) == {
                *ir_requirements(baseline[0]),
                "zeallot",
            }
            assert client.send(requirements={"action": "get"})["structuredContent"][
                "requirements"
            ]["r"] == ["praise"]
            assert inspections.read_bytes() == b"1"
            client.expect(
                "[starting new worker]\n42\n[done]",
                session="beta",
                control="restart",
                requirements={"action": "reset"},
                python="6 * 7",
            )
            assert ir_run_records(record) == runs
            return client.finish()


@requires(POSIX, R, command("ir"), command("rustc"))
@executions(DIRECT, SANDBOXED)
def test_shares_inflight_failure_and_retries_ordinary_cell(
    binary: Path, execution: Execution
) -> Transcript:
    failure = "temporarily unavailable package repository"
    r_environment, _ = r_test_environment()
    with (
        discovery_environment(r_home=Path(r_environment["R_HOME"])) as (
            probe,
            discovery,
        ),
        closing(FifoCheckpoint.create(discovery.root / "ir-started")) as started,
        closing(FifoCheckpoint.create(discovery.root / "ir-release")) as release,
    ):
        root = discovery.root
        environment, record = recording_ir_environment(
            root, fail_requirement="DBI", failure_output=failure
        )
        environment.pop("R_HOME")
        environment["PATH"] = os.pathsep.join((probe["PATH"], environment["PATH"]))
        environment.update(
            MCP_CONSOLE_TEST_IR_BLOCK_REQUIREMENT="DBI",
            MCP_CONSOLE_TEST_IR_STARTED=str(started.path),
            MCP_CONSOLE_TEST_IR_RELEASE=str(release.path),
            MCP_CONSOLE_TEST_IR_RECOVERED=str(root / "recovered"),
        )
        with McpClient(
            binary,
            startup_arguments(execution, Path(sys.executable)),
            environment,
            root,
        ) as client:
            client.initialize_and_list_tools()
            discovery.wait("both cells can be admitted before discovery completes")
            # Register the name without executing its bundled cell while discovery is gated.
            pending = client.send(
                session="alpha", control="restart", python="withheld = 1", timeout_ms=0
            )
            assert pending["isError"] and "cell was not run" in str(pending), pending
            queued = client.send(session="alpha", stdin="stale\n", timeout_ms=0)
            assert not queued["isError"], queued
            for session, source in (("default", "1 + 1"), ("alpha", "6 * 7")):
                client.send(session=session, python=source, timeout_ms=0)
                assert phase_progress(last_tool_text(client)) == "startup"
                assert without_elapsed(last_tool_text(client)) == RUNNING

            discovery.release()
            started.wait("package preparation is blocked", client=client)
            for session in ("default", "alpha"):
                # Keep the actual poll that observes this session in preparation.
                # Earlier polls can still see the transition out of shared discovery.
                first_poll = len(client.transcript)
                deadline = client.response_deadline()
                while True:
                    client.send(session=session, timeout_ms=100)
                    text = last_tool_text(client)
                    assert without_elapsed(text) == RUNNING, text
                    if phase_progress(text) == "dependency preparation":
                        break
                    assert (
                        phase_progress(text) == "startup"
                        and time.monotonic() < deadline
                    ), text
                client.transcript[first_poll:] = [client.transcript[-1]]
            # Allow one failing attempt and one ordinary retry after recovery.
            release.release()
            release.release()
            for session in ("default", "alpha"):
                result = client.send(session=session, timeout_ms=60_000)
                assert result["isError"], result
                assert failure in result["content"][0]["text"], result
            attempts = ir_run_records(record)
            assert len(attempts) == 1, [ir_requirements(run) for run in attempts]

            Path(environment["MCP_CONSOLE_TEST_IR_RECOVERED"]).touch()
            client.expect(
                '[input requested: ""]\nfresh 42\n',
                session="alpha",
                python="print(input(), 6 * 7)",
                stdin="fresh\n",
            )
            client.expect("2\n", session="default", python="1 + 1")
            assert len(ir_run_records(record)) == 2
            return client.finish()


@requires(POSIX, R, command("ir"))
@executions(DIRECT, SANDBOXED)
def test_named_cell_reports_unattended_eager_failure_before_retry(
    binary: Path, execution: Execution
) -> Transcript:
    return eager_failure_before_retry(binary, execution, changed=False)


@requires(POSIX, R, command("ir"))
@executions(DIRECT, SANDBOXED)
def test_changed_cell_reports_eager_failure_before_preparation(
    binary: Path, execution: Execution
) -> Transcript:
    return eager_failure_before_retry(binary, execution, changed=True)


def eager_failure_before_retry(
    binary: Path, execution: Execution, *, changed: bool
) -> Transcript:
    failure = "temporarily unavailable package repository"
    with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
        root = Path(temporary).resolve()
        environment, record = recording_ir_environment(
            root, fail_requirement="DBI", failure_output=failure
        )
        recovered = root / "recovered"
        environment["MCP_CONSOLE_TEST_IR_RECOVERED"] = str(recovered)
        endpoint = root / "control.sock"
        arguments = startup_arguments(
            execution, Path(sys.executable), "--control-socket", str(endpoint)
        )
        with McpClient(binary, arguments, environment, root) as client:
            client.initialize_and_list_tools()
            # Status activates the recording without collecting the eager failure.
            with ControlClient(endpoint) as control:
                control.request(op="status")
            event = await_event(client, root, "startup_failed")
            assert failure in event["message"], event
            assert len(ir_run_records(record)) == 1
            recovered.touch()
            session = "default" if changed else "alpha"
            first = client.send(
                session=session,
                **({"requirements": {"r": ["praise"]}} if changed else {}),
                python="rejected = True",
            )
            assert first["isError"] and failure in first["content"][0]["text"], first
            assert len(ir_run_records(record)) == 1
            client.expect(
                "42\n",
                session=session,
                python='assert "rejected" not in globals(); 6 * 7',
            )
            client.expect(
                "2\n", session="alpha" if changed else "default", python="1 + 1"
            )
            assert len(ir_run_records(record)) == 2
            return client.finish()


@requires(POSIX, R, command("ir"))
def test_interrupt_preparer_preserves_named_cell(binary: Path) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        environment, record = recording_ir_environment(
            root, fail_requirement="tidyverse", failure_output="fixture package outage"
        )
        with (
            closing(FifoCheckpoint.create(root / "ir-started")) as started,
            closing(FifoCheckpoint.create(root / "ir-release")) as release,
        ):
            environment.update(
                MCP_CONSOLE_TEST_IR_BLOCK_REQUIREMENT="tidyverse",
                MCP_CONSOLE_TEST_IR_RECOVERED=str(root / "unavailable"),
                MCP_CONSOLE_TEST_IR_STARTED=str(started.path),
                MCP_CONSOLE_TEST_IR_RELEASE=str(release.path),
            )
            with McpClient(
                binary,
                DIRECT.serve(
                    "-c", "cache=host", "-c", f"python={json.dumps(sys.executable)}"
                ),
                environment,
                root,
            ) as client:
                client.initialize_and_list_tools()
                started.wait("default owns the first package attempt", client=client)
                client.send(session="default", python="old = True", timeout_ms=0)
                pending = client.start_send(
                    session="alpha", python="6 * 7", timeout_ms=60_000
                )
                call = await_event(
                    client,
                    root,
                    "tool_call",
                    lambda event: event["request_id"] == pending["id"],
                )

                def same_call(event: dict) -> bool:
                    return event["call_id"] == call["call_id"]

                await_event(client, root, "source_admitted", same_call)
                # Release the response claim so a poll can observe alpha's
                # subscription before the interrupt targets the first preparer.
                client.notify("notifications/cancelled", requestId=pending["id"])
                await_event(client, root, "tool_result", same_call)
                deadline = client.response_deadline()
                first = len(client.transcript)
                while True:
                    client.send(session="alpha", timeout_ms=100)
                    assert without_elapsed(last_tool_text(client)) == RUNNING
                    if (
                        phase_progress(last_tool_text(client))
                        == "dependency preparation"
                    ):
                        break
                    assert time.monotonic() < deadline
                client.transcript[first:] = [client.transcript[-1]]
                interrupted = client.send(
                    session="default", control="interrupt", timeout_ms=2000
                )
                assert interrupted["isError"] and "interrupt" in str(interrupted), (
                    interrupted
                )
                client.expect(
                    "[starting new worker]\n2\n[done]",
                    session="default",
                    control="restart",
                    requirements={"action": "set", "r": []},
                    python="1 + 1",
                )
                release.release()
                release.release()
                result = client.send(
                    session="alpha", timeout_ms=int(client.response_timeout * 1000)
                )
                assert not result[
                    "isError"
                ] and "skipping default R package `tidyverse`" in last_tool_text(
                    client
                ), result
                assert last_tool_text(client).endswith("42\n")
                assert (
                    sum(
                        "tidyverse" in ir_requirements(run)
                        for run in ir_run_records(record)
                    )
                    == 2
                )
                client.expect("3\n", session="default", python="1 + 2")
                return client.finish()


@requires(POSIX, R, command("ir"))
def test_prepare_leaves_eager_error_for_mcp(binary: Path) -> TranscriptWithCompanions:
    with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
        root = Path(temporary).resolve()
        environment, record = recording_ir_environment(root, fail_requirement="DBI")
        recovered = root / "recovered"
        environment["MCP_CONSOLE_TEST_IR_RECOVERED"] = str(recovered)
        endpoint = root / "control.sock"
        with McpClient(
            binary,
            startup_arguments(
                DIRECT,
                Path(sys.executable),
                "--control-socket",
                str(endpoint),
                "-c",
                'r.packages=["DBI"]',
            ),
            environment,
            root,
        ) as client:
            client.initialize_and_list_tools()
            with ControlClient(endpoint) as control:
                control.request(op="create", session="default")
                failure = await_event(client, root, "startup_failed")["message"]
                recovered.touch()
                prepared = control.request(
                    op="prepare", requirements={"r": ["DBI"]}, session="default"
                )
                assert prepared["result"]["status"] == "prepared", prepared
            assert len(ir_run_records(record)) == 2
            poll = client.send(session="default")
            assert poll["isError"] and failure in poll["content"][0]["text"], poll
            client.expect("42\n", python="6 * 7")
            return TranscriptWithCompanions(
                client.finish(), {"control.yaml": control.transcript}
            )


@requires(POSIX, R, command("ir"))
def test_reuses_infrastructure_explicitly_requested_from_defaults(
    binary: Path,
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        environment, record = recording_ir_environment(root, fail_requirement="DBI")
        available = root / "available"
        available.touch()
        environment["MCP_CONSOLE_TEST_IR_RECOVERED"] = str(available)
        with McpClient(
            binary,
            DIRECT.serve(
                "-c", "cache=host", "-c", f"python={json.dumps(sys.executable)}"
            ),
            environment,
            root,
        ) as client:
            client.initialize_and_list_tools()
            client.expect("2\n", python="1 + 1")
            runs = ir_run_records(record)
            available.unlink()
            client.expect(
                "42\n",
                session="alpha",
                requirements={"r": ["DBI", "tidyverse"]},
                python="6 * 7",
            )
            assert ir_run_records(record) == runs
            return client.finish()


@requires(POSIX, R, command("ir"))
def test_live_named_control_survives_unattended_package_failure(
    binary: Path,
) -> TranscriptWithCompanions:
    with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
        root = Path(temporary).resolve()
        env, _ = recording_ir_environment(
            root, fail_requirement="praise", failure_output="package unavailable"
        )
        with (
            closing(FifoCheckpoint.create(root / "started")) as started,
            closing(FifoCheckpoint.create(root / "release")) as release,
        ):
            env.update(
                MCP_CONSOLE_TEST_IR_BLOCK_REQUIREMENT="praise",
                MCP_CONSOLE_TEST_IR_RECOVERED=str(root / "missing"),
                MCP_CONSOLE_TEST_IR_STARTED=str(started.path),
                MCP_CONSOLE_TEST_IR_RELEASE=str(release.path),
            )
            endpoint = root / "control.sock"
            with McpClient(
                binary,
                startup_arguments(
                    DIRECT,
                    Path(sys.executable),
                    "-c",
                    'r.packages=["praise"]',
                    "--control-socket",
                    str(endpoint),
                ),
                env,
                root,
            ) as client:
                client.initialize_and_list_tools()
                started.wait("default preparation blocked", client=client)
                with ControlClient(endpoint) as control:
                    client.expect(
                        "41\n",
                        session="alpha",
                        requirements={"action": "set", "r": []},
                        python="answer = 41; print(answer)",
                    )
                    release.release()
                    failure = await_event(client, root, "startup_failed")["message"]
                    status = control.request(op="status", session="alpha")
                    assert status["result"]["state"] == "idle", status
                    result = control.request(
                        op="evaluate",
                        session="alpha",
                        language="python",
                        code="answer + 1",
                    )
                    assert result["result"]["isError"] is False, result
                    assert result["result"]["content"] == [
                        {"type": "text", "text": "42\n"}
                    ], result
                    inspection = client.send(
                        session="alpha", requirements={"action": "get"}
                    )
                    assert inspection["structuredContent"]["requirements"]["r"] == [], (
                        inspection
                    )
                    client.expect(
                        "42\n", session="alpha", python="answer += 1; print(answer)"
                    )
                    client.expect("\n[idle]", session="alpha")
                    restarted = client.send(session="alpha", control="restart")
                    assert not restarted["isError"], restarted
                    poll = client.send(session="default")
                    assert poll["isError"] and failure in str(poll), poll
                return TranscriptWithCompanions(
                    client.finish(), {"control.yaml": control.transcript}
                )


@requires(POSIX, R, command("ir"))
def test_dispatches_each_startup_declaration_once(binary: Path) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        env, record = recording_ir_environment(root)
        with (
            closing(FifoCheckpoint.create(root / "started")) as started,
            closing(FifoCheckpoint.create(root / "release")) as release,
        ):
            env.update(
                MCP_CONSOLE_TEST_IR_BLOCK_REQUIREMENT="praise",
                MCP_CONSOLE_TEST_IR_STARTED=str(started.path),
                MCP_CONSOLE_TEST_IR_RELEASE=str(release.path),
            )
            with McpClient(
                binary, startup_arguments(DIRECT, Path(sys.executable)), env, root
            ) as client:
                client.initialize_and_list_tools()
                client.expect("2\n", python="1 + 1")
                calls = []
                try:
                    for name in ("alpha", "beta"):
                        calls.append(
                            client.start_send(
                                session=name,
                                requirements={"r": ["praise"]},
                                python="6 * 7",
                            )
                        )
                        if name == "alpha":
                            started.wait(
                                "first resolver is preparing praise", client=client
                            )
                    client.expect(
                        "3\n",
                        session="gamma",
                        requirements={"r": ["zeallot"]},
                        python="1 + 2",
                    )
                finally:
                    # Let duplicate dispatches finish so the count catches them.
                    release.release()
                    release.release()
                client.receive_many(calls)
                for call in calls:
                    assert call["result"]["content"][0]["text"] == "42\n", call
                release.release()
                client.expect(
                    "4\n",
                    session="delta",
                    requirements={"r": ["praise"]},
                    python="2 + 2",
                )
                runs = [ir_requirements(run) for run in ir_run_records(record)]
                assert sum("praise" in packages for packages in runs) == 1, runs
                assert sum("zeallot" in packages for packages in runs) == 1, runs
                client.expect(
                    "[worker stopped: in-memory state lost]\n[starting new worker]\n5\n[done]",
                    session="alpha",
                    control="restart",
                    requirements={"action": "reset"},
                    python="2 + 3",
                )
                assert len(ir_run_records(record)) == len(runs)
                return client.finish()


@requires(POSIX, NATIVE_FIXTURES, R, command("ir"))
def test_interrupt_during_shared_resolver_close(binary: Path) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        env, _ = recording_ir_environment(root, fail_requirement="praise")
        recovered = root / "recovered"
        armed = root / "hold-next-close"
        with (
            closing(FifoCheckpoint.create(root / "closing")) as closing_host,
            closing(FifoCheckpoint.create(root / "release")) as release,
        ):
            env.update(
                {
                    LOADER_VARIABLE: str(
                        build_interposer(root, "preparation_close_failure")
                    ),
                    "MCP_CONSOLE_TEST_IR_RECOVERED": str(recovered),
                    "MCP_CONSOLE_TEST_CLOSE_ARMED": str(armed),
                    "MCP_CONSOLE_TEST_CLOSE_MARKER": str(closing_host.path),
                    "MCP_CONSOLE_TEST_CLOSE_RELEASE": str(release.path),
                }
            )
            with McpClient(
                binary,
                startup_arguments(
                    DIRECT, Path(sys.executable), "-c", 'r.packages=["praise"]'
                ),
                env,
                root,
            ) as client:
                client.initialize_and_list_tools()
                failed = client.send(session="default")
                assert failed["isError"] and "praise" in str(failed), failed
                recovered.touch()
                armed.touch()
                restart = client.start_send(
                    session="alpha",
                    control="restart",
                    requirements={"r": ["praise"]},
                    python="ran = True",
                )
                try:
                    closing_host.wait("shared preparation is retiring", client=client)
                    interrupted = client.send(
                        session="alpha", control="interrupt", timeout_ms=0
                    )
                    assert not interrupted["isError"], interrupted
                finally:
                    release.release()
                client.receive(restart)
                result = restart["result"]
                assert result["isError"] and "interrupt" in str(result), result
                client.expect(
                    "False\n", session="alpha", python="print('ran' in globals())"
                )
                return client.finish()


@requires(POSIX, PROCESS_EVENTS, R, command("ir"))
def test_eof_retires_stalled_shared_retry(binary: Path) -> Transcript:
    return stalled_shared_retry(binary, restart=False)


@requires(POSIX, PROCESS_EVENTS, R, command("ir"))
def test_eof_retires_stalled_restart_preparation(binary: Path) -> Transcript:
    return stalled_shared_retry(binary, restart=True)


def stalled_shared_retry(binary: Path, *, restart: bool) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        env, _ = recording_ir_environment(
            root, fail_requirement="praise", failure_output="package unavailable"
        )
        with (
            closing(FifoCheckpoint.create(root / "started")) as started,
            closing(FifoCheckpoint.create(root / "release")) as release,
        ):
            env.update(
                MCP_CONSOLE_TEST_IR_BLOCK_REQUIREMENT="praise",
                MCP_CONSOLE_TEST_IR_RECOVERED=str(root / "unavailable"),
                MCP_CONSOLE_TEST_IR_STARTED=str(started.path),
                MCP_CONSOLE_TEST_IR_RELEASE=str(release.path),
            )
            with McpClient(
                binary,
                startup_arguments(
                    DIRECT, Path(sys.executable), "-c", 'r.packages=["praise"]'
                ),
                env,
                root,
            ) as client:
                client.initialize_and_list_tools()
                started.wait("initial preparation", client=client)
                release.release()
                failed = client.send(session="default")
                assert failed["isError"] and "package unavailable" in str(failed)
                server = capture_process_identity(client.process.pid)
                original = local_resolver_owner(server, binary)
                if restart:
                    pending = client.start_send(
                        session="alpha",
                        control="restart",
                        requirements={"r": ["praise"]},
                        python="42",
                    )
                else:
                    client.send(session="alpha", python="42", timeout_ms=0)
                started.wait("named retry owns a new preparation host", client=client)
                host = local_resolver_owner(server, binary, exclude=original)
                assert signal_process(host, signal.SIGSTOP)
                try:
                    wait_for_stopped_process(
                        host[0], os.getpgid(host[0]), client, "shared resolver"
                    )
                    if restart:
                        # Cancel delivery while the admitted restart still owns preparation.
                        client.notify(
                            "notifications/cancelled", requestId=pending["id"]
                        )
                        client.request("ping")
                    release.release()
                    client.stdin.close()
                    client.process.wait(timeout=15)
                finally:
                    if live_processes([host]):
                        signal_process(host, signal.SIGCONT)
                transcript, errors = client.finish_with_standard_error(
                    expected_exit_status=1
                )
                assert (
                    "local resolver setup or retirement deadline exceeded" in errors
                ), errors
                assert not live_processes([host])
                return normalize_recording(transcript, root) + [
                    {"stderr": errors, "shared_resolver_retired": True}
                ]


@requires(POSIX, PROCESS_EVENTS, R, command("ir"), command("rustc"))
def test_eof_retires_stalled_session_resolver(binary: Path) -> Transcript:
    return stalled_session_resolver(binary, capture=False)


@requires(POSIX, PROCESS_EVENTS, R, command("ir"), command("rustc"))
def test_eof_retires_stalled_discovery_capture(binary: Path) -> Transcript:
    return stalled_session_resolver(binary, capture=True)


def stalled_session_resolver(binary: Path, *, capture: bool) -> Transcript:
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
            python = Path(sys.executable)
            if capture:
                # A separate resolver inspects Python before discovery captures
                # the original resolver; package preparation precedes adoption.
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
            else:
                env.update(
                    MCP_CONSOLE_TEST_IR_BLOCK_REQUIREMENT="DBI",
                    MCP_CONSOLE_TEST_IR_STARTED=str(started.path),
                    MCP_CONSOLE_TEST_IR_RELEASE=str(release.path),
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
                    "auxiliary resolver is active before capture or adoption",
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
                    if capture:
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


@requires(POSIX, R, command("ir"))
def test_restart_settles_failing_prelaunch_before_bundled_cell(
    binary: Path,
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        env, _ = recording_ir_environment(
            root, fail_requirement="praise", failure_output="package unavailable"
        )
        with (
            closing(FifoCheckpoint.create(root / "started")) as started,
            closing(FifoCheckpoint.create(root / "release")) as release,
        ):
            env.update(
                MCP_CONSOLE_TEST_IR_BLOCK_REQUIREMENT="praise",
                MCP_CONSOLE_TEST_IR_RECOVERED=str(root / "missing"),
                MCP_CONSOLE_TEST_IR_STARTED=str(started.path),
                MCP_CONSOLE_TEST_IR_RELEASE=str(release.path),
            )
            with McpClient(
                binary,
                startup_arguments(
                    DIRECT, Path(sys.executable), "-c", 'r.packages=["praise"]'
                ),
                env,
                root,
            ) as client:
                client.initialize_and_list_tools()
                started.wait("old prelaunch is preparing", client=client)
                restart = client.start_send(
                    control="restart",
                    requirements={"action": "set"},
                    # fmt: python
                    python=code("""
                        answer = 42
                        print(answer)
                        """),
                )
                try:
                    first = len(client.transcript)
                    deadline = client.response_deadline()
                    while True:
                        probe = client.send(session="default", timeout_ms=0)
                        if "session control is in progress" in str(probe):
                            break
                        assert not probe["isError"] and "worker starting" in str(
                            probe
                        ), probe
                        assert time.monotonic() < deadline, probe
                    client.transcript[first:] = client.transcript[-1:]
                finally:
                    release.release()
                client.receive(restart)
                text = restart["result"]["content"][0]["text"]
                assert "package unavailable" in text and "42\n" in text, restart
                client.expect("42\n", python="answer")
                return normalize_recording(client.finish(), root)


@requires(POSIX, command("uv"))
def test_python_only_retries_startup_packages(binary: Path) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        recorded, started, release = checkpoint_uv_environment(
            root, "console-recovery-probe"
        )
        environment = without_r(root, inherited=recorded)
        (root / "python3").symlink_to(sys.executable)
        (root / "uv").symlink_to(recorded["RETICULATE_UV"])
        write_test_wheel(root, "unrelated_probe", "")
        index = root / "wheels"
        environment.update(
            UV_NO_INDEX="1",
            UV_FIND_LINKS=str(index),
            UV_CACHE_DIR=str(root / "uv-cache"),
        )
        with (
            closing(started),
            closing(release),
            McpClient(
                binary,
                DIRECT.serve(
                    "-c",
                    "cache=host",
                    "-c",
                    'python.managed.packages=["console-recovery-probe"]',
                ),
                environment,
                root,
            ) as client,
        ):
            client.initialize_and_list_tools()
            started.wait("package selection is pending", client=client)
            client.send(session="default", stdin="stale\n", timeout_ms=0)
            client.send(session="default", python="rejected = True", timeout_ms=0)
            release.release()
            failed = client.send(session="default")
            assert failed["isError"] and "console-recovery-probe" in str(failed), failed
            failed["content"][0]["text"] = normalize_python_resolution_error(
                failed["content"][0]["text"], "console-recovery-probe"
            )
            write_test_wheel(root, "console_recovery_probe", "value = 42")
            client.expect(
                '[input requested: ""]\nfresh\n',
                session="default",
                python="print(input())",
                stdin="fresh\n",
            )
            for session in ("default", "alpha"):
                client.expect(
                    "42\n",
                    session=session,
                    # fmt: python
                    python=code("""
                        assert "rejected" not in globals()
                        import console_recovery_probe

                        print(console_recovery_probe.value)
                        """),
                )
            return normalize_recording(client.finish(), root)


if __name__ == "__main__":
    run_this_suite(__file__)
