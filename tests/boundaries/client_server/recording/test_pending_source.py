"""Source ownership when a response precedes actual worker launch."""

import os
import sys
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.integrations.test_control import wait_for_pending_text
from boundaries.client_server.recording.test_boundaries import await_event
from boundaries.client_server.requirements.test_resolution_policy import (
    configured_python_environment,
    gate_startup_return,
)
from boundaries.client_server.python.test_startup import selected_python
from boundaries.client_server.server.test_eager_startup import gated_readiness
from support.assertions import last_result_text
from support.checkpoints import FifoCheckpoint
from support.bundles import bundle_path
from support.client import McpClient
from support.execution import DIRECT, Execution, executions
from support.normalization import code
from support.previews import live_recording_events, recording_events
from support.progress import without_elapsed
from support.python import isolated_python
from support.records import Transcript
from support.requirements import NATIVE_FIXTURES, POSIX, R, command, requires
from support.resolvers import checkpoint_uv_environment
from support.suites import run_this_suite


@requires(POSIX)
@executions(DIRECT)
def test_retains_source_after_an_early_response(
    binary: Path, execution: Execution
) -> Transcript:
    fixtures = Path(__file__).resolve().parents[3] / "fixtures"
    with tempfile.TemporaryDirectory() as directory, ExitStack() as resources:
        workspace = Path(directory)
        reached = resources.enter_context(
            closing(FifoCheckpoint.create(workspace / "reached"))
        )
        release = resources.enter_context(
            closing(FifoCheckpoint.create(workspace / "release"))
        )
        startup = workspace / "startup"
        startup.write_text("ready")
        environment = {
            **os.environ,
            "ZOD_STARTUP_CONTROL": str(startup),
            "MCP_CONSOLE_TEST_REAL_BINARY": str(binary),
            "MCP_CONSOLE_TEST_RELAY_REACHED": str(reached.path),
            "MCP_CONSOLE_TEST_RELAY_RELEASE": str(release.path),
        }
        with McpClient(
            binary,
            execution.serve(
                "--worker",
                str(fixtures / "zod"),
                "--relay",
                str(fixtures / "delayed_relay"),
            ),
            environment,
            workspace,
        ) as client:
            client.initialize_and_list_tools()
            client.send(requirements={"action": "get"})
            try:
                result = client.send(r="echo delayed source", timeout_ms=0)
                reached.wait("evaluation admitted before relay and worker launch")
                assert not result.get("isError"), result
                assert not client.bundle_notices
                preview = last_result_text(client)
                assert preview.endswith("[running; poll with an empty send]"), preview
                (recording,) = (workspace / ".agents/console/sessions").iterdir()
                events = live_recording_events(recording)
                assert not any(
                    event["event"] == "worker_started" for event in events
                ), events
            finally:
                release.release()
            client.expect("zod: delayed source\n")
            source = recording / "sessions/session-001/session.qmd"
            assert source.is_file(), "accepted source was lost after its early response"
            assert "echo delayed source" in source.read_text()
            (notice,) = client.bundle_notices
            assert bundle_path(notice) == source.resolve().parent
            report = source.with_suffix(".md").read_text()
            assert preview not in report, report
            assert report.index("echo delayed source") < report.index(
                "zod: delayed source"
            ), report
            connection = (recording / "transcript.md").read_text()
            assert connection.count(preview) == 1, connection
            assert (
                connection.index("echo delayed source")
                < connection.index(preview)
                < connection.index("zod: delayed source")
            ), connection

            startup.write_text("fail")
            try:
                client.send(session="failed", r="echo never ran", timeout_ms=0)
                reached.wait("named session admitted before acquisition", client=client)
                pending = last_result_text(client)
                assert pending.endswith("[running; poll with an empty send]"), pending
            finally:
                release.release()
            await_event(
                client,
                workspace,
                "worker_ended",
                lambda event: event["session_id"] == 2,
            )
            failure = client.send(session="failed")
            diagnostics = last_result_text(client)
            assert (
                failure["isError"] and "[worker exited with status 86]" in diagnostics
            )
            _, failed = client.bundle_notices
            report = (bundle_path(failed) / "session.md").read_text()
            startup_output, submission = report.split("## Submission")
            assert "echo never ran" in submission and pending not in report, report
            connection = (recording / "transcript.md").read_text()
            failed_call = connection.split("echo never ran")[1]
            assert failed_call.index(pending) < failed_call.index(diagnostics), (
                failed_call
            )
            assert startup_output.count(diagnostics) == 1 and "## Cell" not in report, (
                report
            )
            assert diagnostics not in source.with_suffix(".md").read_text()

            # A blocking restart can admit its cell after cancellation has
            # finished the MCP response. Hold the relay until that result.
            startup.write_text("ready")
            try:
                pending = client.start_send(
                    session="late", control="restart", r="echo admitted later"
                )
                reached.wait("restart before worker acquisition", client=client)
                client.notify("notifications/cancelled", requestId=pending["id"])
                client.request("ping")
                cancelled = await_event(
                    client, workspace, "tool_result", lambda event: "error" in event
                )
                assert "request cancelled" in cancelled["error"]["message"], cancelled
            finally:
                release.release()
            await_event(
                client,
                workspace,
                "cell_ended",
                lambda event: event["call_id"] == cancelled["call_id"],
            )
            client.expect(
                "[starting new worker]\nzod: admitted later\n[done]", session="late"
            )
            _, _, late = client.bundle_notices
            bundle = bundle_path(late)
            assert (bundle / "session.qmd").read_text().count(
                "echo admitted later"
            ) == 1
            report = (bundle / "session.md").read_text()
            assert report.count("echo admitted later") == 1, report
            assert report.index("echo admitted later") < report.index(
                "zod: admitted later"
            ), report
            return client.finish()


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_early_requirements_record_source_only_on_the_executing_worker(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        fixture, started, release = checkpoint_uv_environment(root, "packaging")
        env = configured_python_environment(root, fixture, resolution="explicit")
        with (
            closing(started),
            closing(release),
            McpClient(binary, execution.serve(), env, root) as client,
        ):
            client.initialize_and_list_tools()
            # fmt: python
            source = code("""
                import six

                print(six.__name__)
                """)
            try:
                # The default worker is already preparing its own packages
                # when the first cell asks for a different environment.
                started.wait("preparing the default worker", client=client)
                client.send(
                    python=source, requirements={"python": ["six"]}, timeout_ms=0
                )
                assert without_elapsed(last_result_text(client)) == (
                    "\n[running; poll with an empty send]"
                )
            finally:
                release.release()
            assert not client.bundle_notices
            client.expect("six\n", session="default")
            (notice,) = client.bundle_notices
            assert bundle_path(notice).name == "session-002"
            transcript = client.finish()
        (recording,) = (root / ".agents/console/sessions").iterdir()
        capture = recording_events(recording)
        associations = [
            event["session_id"]
            for event in capture
            if event["event"] == "source_associated"
        ]
        assert associations == [2], associations
        (cell,) = [event for event in capture if event["event"] == "cell_started"]
        assert cell["owner"]["session_id"] == 2, cell
        (document,) = (recording / "sessions").glob("session-*/session.qmd")
        assert document.parent.name == "session-002"
        assert document.read_text().count(source) == 1
        return transcript


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_early_dependency_rejection_stays_with_its_submission(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        fixture, started, release = checkpoint_uv_environment(root, "packaging")
        env = configured_python_environment(root, fixture)
        with (
            closing(started),
            closing(release),
            McpClient(binary, execution.serve(), env, root) as client,
        ):
            client.initialize_and_list_tools()
            try:
                started.wait("preparing the default worker", client=client)
                client.send(
                    python="import six", requirements={"python": ["six"]}, timeout_ms=0
                )
                running = without_elapsed(last_result_text(client))
                assert running == "\n[running; poll with an empty send]"
            finally:
                release.release()
            failed = client.send()
            rejection = last_result_text(client)
            assert failed["isError"] and "python.managed.resolution=fixed" in rejection
            transcript = client.finish()
        (notice,) = client.bundle_notices
        bundle = bundle_path(notice)
        report = (bundle / "session.md").read_text()
        assert report.count(rejection) == 1 and "## Cell" not in report, report
        assert report.index("import six") < report.index(rejection), report
        assert running not in report and "[elapsed:" not in report, report
        connection = (bundle.parents[1] / "transcript.md").read_text()
        assert (
            connection.index("import six")
            < connection.index(running)
            < connection.index(rejection)
        )
        return transcript


@requires(R, NATIVE_FIXTURES, POSIX)
@executions(DIRECT)
def test_cancelled_interrupt_keeps_rejection_with_its_submission(
    binary: Path, execution: Execution
) -> Transcript:
    return cancelled_interrupt(binary, execution, active=False)


@requires(NATIVE_FIXTURES, POSIX)
@executions(DIRECT)
def test_cancelled_interrupt_rejects_new_code_while_startup_is_active(
    binary: Path, execution: Execution
) -> Transcript:
    return cancelled_interrupt(binary, execution, active=True)


def cancelled_interrupt(
    binary: Path, execution: Execution, *, active: bool
) -> Transcript:
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        root = Path(directory).resolve()
        endpoint = root / "control.sock"
        environment = None
        if active:
            # Keep the first evaluation alive through SIGINT and until
            # the cancelled interrupt's rejection has been collected.
            python, site = isolated_python(root)
            environment = selected_python(root, python)
            environment["MCP_CONSOLE_LANGUAGES"] = "python"
            environment["MCP_CONSOLE_TEST_RELAY_READ_AWAIT_MATCH"] = "startup held"
            (site / "sitecustomize.py").write_text(
                # fmt: python
                code(rf"""
                    import signal
                    import sys

                    if sys.argv[0] != "-c":
                        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
                        sys.stdout.write("startup held\n")
                        sys.stdout.flush()
                        with open({str(root / "finish")!r}, "rb", buffering=0) as gate:
                            assert gate.read(1) == b"1"
                        signal.signal(signal.SIGINT, previous)
                    """)
            )
            source = "unrun = True"
            submission = {"python": source}
            rejection = "interrupted evaluation is still active; cell was not run"
        else:
            source = 'stop("not evaluated")'
            submission = {"r": source, "requirements": {}}
            rejection = (
                "at least one of `requirements.r`, `requirements.python`, "
                "or `requirements.duckdb` is required"
            )
        with (
            closing(FifoCheckpoint.create(root / "finish")) as finish,
            closing(FifoCheckpoint.create(root / "grace")) as grace,
            closing(FifoCheckpoint.create(root / "validate")) as validate,
            gated_readiness(
                binary,
                execution,
                root,
                "interrupt_grace_checkpoint",
                {
                    "MCP_CONSOLE_TEST_INTERRUPT_GRACE_REACHED": str(grace.path),
                    "MCP_CONSOLE_TEST_INTERRUPT_GRACE_RELEASE": str(validate.path),
                },
                "--control-socket",
                str(endpoint),
                environment=environment,
            ) as (client, start),
        ):
            try:
                if active:
                    client.send(python="first = True", timeout_ms=0)
                # Cancellation during startup drops the observer. Interrupt
                # admission still owns the cell until validation completes.
                pending = client.start_send(
                    control="interrupt", timeout_ms=60000, **submission
                )
                call = await_event(
                    client,
                    root,
                    "tool_call",
                    lambda e: e["request_id"] == pending["id"],
                )
                client.request("ping")
                start.release()
                grace.wait("interrupt acknowledged", client=client)
                client.notify("notifications/cancelled", requestId=pending["id"])
                client.request("ping")
                cancelled = await_event(
                    client,
                    root,
                    "tool_result",
                    lambda e: e["call_id"] == call["call_id"],
                )
                assert "request cancelled" in cancelled["error"]["message"]
                # Collect R's interrupt newline and the rejection in one poll.
                if not active:
                    wait_for_pending_text(endpoint, "\n")
            finally:
                validate.release()
            try:
                wait_for_pending_text(endpoint, rejection)
                result = client.send(
                    session="default", **({"timeout_ms": 0} if active else {})
                )
                assert result["isError"] and rejection in last_result_text(client)
            finally:
                finish.release()
            if active:
                client.expect()
            transcript = client.finish()
        (notice,) = client.bundle_notices
        bundle = bundle_path(notice)
        report = (bundle / "session.md").read_text()
        assert "## Cell" not in report, report
        for text in (report, (bundle.parents[1] / "transcript.md").read_text()):
            assert text.count(rejection) == 1, text
            assert (
                text.index(source)
                < text.index("request cancelled")
                < text.index(rejection)
            )
        return transcript


@requires(NATIVE_FIXTURES, command("uv"))
@executions(DIRECT)
def test_restart_retires_pending_source(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory, ExitStack() as resources:
        root = Path(directory)
        fixture, resolving, unblock = checkpoint_uv_environment(root, "six")
        resources.callback(resolving.close)
        resources.callback(unblock.close)
        env = configured_python_environment(root, fixture, resolution="explicit")
        ready, release = gate_startup_return(root, resources, env)
        with McpClient(binary, execution.serve(), env, root) as client:
            client.transcript.append(
                {
                    "scenario": "Restart cancels the first cell before preparation selects its worker.",
                    "fixture": "Hold startup until the cell is admitted, then block uv while it prepares six.",
                }
            )
            client.initialize_and_list_tools()
            try:
                ready.wait("prewarmed worker before startup returns", client=client)
                client.send(
                    python="import six",
                    note="An abandoned import.",
                    requirements={"python": ["six"]},
                    timeout_ms=0,
                )
                assert without_elapsed(last_result_text(client)) == (
                    "\n[running; poll with an empty send]"
                )
            finally:
                release.release()
            try:
                resolving.wait("preparing the early cell", client=client)
                client.send(control="restart")
            finally:
                unblock.release()
            await_event(client, root, "source_finished")
            transcript = client.finish()
        (recording,) = (root / ".agents/console/sessions").iterdir()
        events = recording_events(recording)
        assert not [event for event in events if event["event"] == "source_associated"]
        assert not client.bundle_notices
        assert not list((recording / "sessions").glob("session-*/session.*"))
        return transcript


if __name__ == "__main__":
    run_this_suite(__file__)
