#!/usr/bin/env -S uv run --script

import json
import os
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.integrations.test_control import ControlClient
from boundaries.client_server.recording.test_boundaries import await_event
from support.assertions import last_tool_text
from support.checkpoints import FifoCheckpoint
from support.client import McpClient
from support.discovery import discovery_environment
from support.execution import DIRECT, SANDBOXED, Execution, executions
from support.normalization import code
from support.progress import RUNNING, phase_progress, without_elapsed
from support.python import isolated_python
from support.r import r_test_environment
from support.records import Transcript
from support.requirements import POSIX, R, command, requires
from support.resolvers import ir_requirements, ir_run_records, recording_ir_environment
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
            reset = client.send(
                session="beta",
                control="restart",
                requirements={"action": "reset"},
                python="6 * 7",
            )
            assert not reset["isError"], reset
            assert last_tool_text(client).endswith("42\n"), last_tool_text(client)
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
            client.expect("42\n", session="alpha", python="6 * 7")
            client.expect("2\n", session="default", python="1 + 1")
            assert len(ir_run_records(record)) == 2
            return client.finish()


@requires(POSIX, R, command("ir"))
@executions(DIRECT, SANDBOXED)
def test_named_cell_reports_unattended_eager_failure_before_retry(
    binary: Path, execution: Execution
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
            first = client.send(session="alpha", python="rejected = True")
            assert first["isError"] and failure in first["content"][0]["text"], first
            assert len(ir_run_records(record)) == 1
            client.expect(
                "42\n",
                session="alpha",
                python='assert "rejected" not in globals(); 6 * 7',
            )
            client.expect("2\n", session="default", python="1 + 1")
            assert len(ir_run_records(record)) == 2
            return client.finish()


if __name__ == "__main__":
    run_this_suite(__file__)
