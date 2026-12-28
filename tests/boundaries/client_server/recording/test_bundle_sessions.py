"""Portable reports preserve journal notes and logical session ownership."""

import json
import os
import signal
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.integrations.test_control import wait_for_pending_text
from boundaries.client_server.python.test_startup import selected_python
from boundaries.client_server.recording.test_boundaries import await_event
from boundaries.client_server.recording.test_intervals import events
from boundaries.client_server.server.test_eager_startup import gated_python_inspection
from support.assertions import wait_for_worker_ready
from support.checkpoints import FifoCheckpoint
from support.bundles import bundle_path, normalize_bundle_locations
from support.client import McpClient
from support.control import ControlClient
from support.execution import DIRECT, RUNTIME, SANDBOXED, Execution, executions
from support.native import LOADER_VARIABLE, build_interposer
from support.normalization import code, normalize_recording
from support.previews import compact_previews
from support.progress import RUNNING
from support.records import Transcript
from support.requirements import NATIVE_FIXTURES, POSIX, requires
from support.suites import run_this_suite


@requires(NATIVE_FIXTURES, POSIX)
def test_note_announces_planned_bundle_while_writer_is_blocked(
    binary: Path,
) -> Transcript:
    note = "Compare sales by region."
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with (
            closing(FifoCheckpoint.create(root / "observed")) as observed,
            closing(FifoCheckpoint.create(root / "release")) as release,
            McpClient(
                binary,
                DIRECT.serve(
                    "--no-config",
                    "-c",
                    "languages=[python]",
                    "-c",
                    "python=" + json.dumps(sys.executable),
                ),
                os.environ
                | {
                    LOADER_VARIABLE: str(
                        build_interposer(root, "recording_observation")
                    ),
                    "MCP_CONSOLE_TEST_OBSERVED_TEXT": note,
                    "MCP_CONSOLE_TEST_JOURNAL_OBSERVED": str(observed.path),
                    "MCP_CONSOLE_TEST_JOURNAL_RELEASE": str(release.path),
                },
                root,
            ) as client,
        ):
            client.initialize_and_list_tools()
            wait_for_worker_ready(client, "worker ready before the first note")
            assert not client.bundle_notices
            client.recording_receipts = False
            call = client.start_send(note=note)
            try:
                observed.wait(
                    "journal holds the first note before projection", client=client
                )
                client.receive(call, raw=True)
                (recording,) = (root / ".agents/console/sessions").iterdir()
                bundle = recording.resolve() / "sessions/session-001"
                assert not bundle.exists()
                notice, done = call["result"]["content"]
                assert done == {"type": "text", "text": "[done]"}
                assert notice["_meta"] == {"mcp-console/session-bundle": True}
                assert bundle_path(notice["text"]) == bundle
                notice["text"] = normalize_bundle_locations(notice["text"])
            finally:
                release.release()
            transcript = client.finish()
        for filename in ("session.qmd", "session.md"):
            assert (bundle / filename).read_text().count(note) == 1
        return normalize_recording(transcript, root)


@executions(RUNTIME)
def test_bundles_keep_notes_without_source_and_in_call_order(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with McpClient(
            binary,
            execution.serve(),
            selected_python(root, Path(sys.executable)),
            root,
        ) as client:
            client.initialize_and_list_tools()
            wait_for_worker_ready(client, "worker acquired before the journal note")
            client.expect(note="First record the question.")
            (recording,) = (root / ".agents/console/sessions").iterdir()
            bundle = recording / "sessions/session-001"
            for filename in ("session.qmd", "session.md"):
                document = (bundle / filename).read_text()
                assert document.count("First record the question.") == 1, document
            assert len(client.bundle_notices) == 1, client.bundle_notices
            client.expect(
                "measurement\n",
                note="Then measure the result.",
                python="print('measurement')",
            )
            client.expect(note="Finally explain the measurement.")
            for filename in ("session.qmd", "session.md"):
                document = (bundle / filename).read_text()
                fragments = [
                    "First record the question.",
                    "Then measure the result.",
                    "print('measurement')",
                    "Finally explain the measurement.",
                ]
                offsets = [document.index(fragment) for fragment in fragments]
                assert offsets == sorted(offsets), document
                assert all(document.count(fragment) == 1 for fragment in fragments)
            return normalize_recording(client.finish(), root)


@executions(RUNTIME)
def test_named_bundles_keep_pending_notes_and_rejected_results(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with McpClient(
            binary,
            execution.serve(),
            selected_python(root, Path(sys.executable)),
            root,
        ) as client:
            client.initialize_and_list_tools()
            wait_for_worker_ready(client, "default worker ready before named workers")
            client.expect(note="Beta's question before acquisition.", session="beta")
            assert not client.bundle_notices
            for session in ("alpha", "beta"):
                client.expect(
                    f"{session}\n", python=f"print('{session}')", session=session
                )
            rejected = client.send(requirements={}, session="alpha")
            assert rejected["isError"], rejected
            error = rejected["content"][0]["text"]
            transcript = client.finish()

        (recording,) = (root / ".agents/console/sessions").iterdir()
        workers = [
            event for event in events(recording) if event["event"] == "worker_started"
        ]
        assert [worker.get("session", "default") for worker in workers] == [
            "default",
            "alpha",
            "beta",
        ], workers
        assert not (recording / "sessions/session-001").exists()
        for worker, notice in zip(workers[1:], client.bundle_notices, strict=True):
            session = worker["session"]
            bundle = recording / f"sessions/session-{worker['session_id']:03}"
            assert bundle_path(notice).samefile(bundle), notice
            report = (bundle / "session.md").read_text()
            assert (error in report) is (session == "alpha"), report
            for filename in ("session.qmd", "session.md"):
                document = (bundle / filename).read_text()
                assert ("Beta's question before acquisition." in document) is (
                    session == "beta"
                ), document
                assert f"print('{session}')" in document, document
                other = "beta" if session == "alpha" else "alpha"
                assert f"print('{other}')" not in document, document
        return normalize_recording(transcript, root)


@requires(POSIX)
@executions(DIRECT, SANDBOXED)
def test_note_before_restart_keeps_failed_worker_diagnostics(
    binary: Path, execution: Execution
) -> Transcript:
    worker = Path(__file__).resolve().parents[3] / "fixtures/zod"
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        root = Path(directory)
        control = root / "startup"
        control.write_text("fail")
        endpoint = root / "control.sock"
        with McpClient(
            binary,
            execution.serve("--worker", str(worker), "--control-socket", str(endpoint)),
            os.environ | {"ZOD_STARTUP_CONTROL": str(control)},
            root,
        ) as client:
            client.initialize_and_list_tools()
            note = "Investigate the startup failure."
            client.expect(note=note)
            assert not client.bundle_notices
            failed = client.send(control="restart")
            diagnostics = (
                "[worker sideband read failed: worker sideband closed]\n"
                "[worker exited with status 86]"
            )
            assert failed["isError"] and diagnostics in failed["content"][0]["text"]
            client.expect(note="Check the named worker.", session="alpha")
            with ControlClient(endpoint) as integrator:
                hidden = integrator.request(
                    op="evaluate",
                    session="alpha",
                    language="r",
                    code="echo private startup",
                    record=False,
                    busy="wait",
                    wait_ms=30000,
                )["result"]
                assert hidden["isError"] and diagnostics in hidden["content"][0]["text"]
            client.expect("\n[stopped]", session="alpha")
            transcript = client.finish()
        notice, named = client.bundle_notices
        report = (bundle_path(notice) / "session.md").read_text()
        assert report.count(note) == 1 and report.count(diagnostics) == 1, report
        assert "## Startup output" in report and "## Cell" not in report, report
        exit_status = "[worker exited with status 86]"
        bundle = bundle_path(named)
        for path, count in (
            (bundle / "session.md", 1),
            (bundle.parents[1] / "transcript.md", 2),
        ):
            text = path.read_text()
            assert text.count(exit_status) == count and "private startup" not in text, (
                text
            )
        assert "private startup" not in (bundle / "session.qmd").read_text()
        return normalize_recording(transcript, root)


@requires(POSIX)
@executions(DIRECT)
def test_failure_collected_after_replacement_stays_with_original_worker(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with (
            closing(FifoCheckpoint.create(root / "release")) as release,
            McpClient(
                binary,
                execution.serve(),
                selected_python(root, Path(sys.executable)),
                root,
            ) as client,
        ):
            client.initialize_and_list_tools()
            client.expect("original\n", python="print('original')")
            try:
                pending = client.send(
                    timeout_ms=0,
                    # fmt: python
                    python=code("""
                        import os

                        with open("release", "rb", buffering=0) as gate:
                            gate.read(1)
                        os._exit(17)
                        """),
                )
                assert pending["content"][0]["text"].endswith(RUNNING), pending
            finally:
                release.release()
            await_event(
                client, root, "worker_ready", lambda event: event["session_id"] == 2
            )
            failed = client.send(session="default")
            diagnostics = (
                "[worker sideband read failed: worker sideband closed]\n"
                "[worker exited with status 17]\n"
                "[worker stopped: in-memory state lost]"
            )
            assert failed["isError"] and diagnostics in failed["content"][0]["text"], (
                failed
            )
            client.expect("replacement\n", python="print('replacement')")
            transcript = client.finish()
        original, replacement = [
            (bundle_path(notice) / "session.md").read_text()
            for notice in client.bundle_notices
        ]
        assert original.count(diagnostics) == 1 and "os._exit(17)" in original, original
        assert all(line not in replacement for line in diagnostics.splitlines()), (
            replacement
        )
        assert "os._exit(17)" not in replacement, replacement
        assert "print('replacement')" in replacement, replacement
        return normalize_recording(transcript, root)


@contextmanager
def python_control(
    binary: Path, execution: Execution
) -> Iterator[tuple[Path, McpClient, Path]]:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="console-bundle-") as directory:
        root = Path(directory)
        endpoint = root / "control.sock"
        with McpClient(
            binary,
            execution.serve("--control-socket", str(endpoint)),
            selected_python(root, Path(sys.executable)),
            root,
        ) as client:
            client.initialize_and_list_tools()
            yield root, client, endpoint


@requires(POSIX)
@executions(DIRECT)
def test_aggregate_poll_marks_an_omitted_prompt(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
        root = Path(temporary).resolve()
        endpoint = root / "control.sock"
        names = ("one", "two", "zeta")
        with gated_python_inspection(
            binary, execution, root, "--control-socket", str(endpoint)
        ) as (client, gate):
            client.send(
                r="stop('must not execute')",
                requirements={"python": ["six"]},
                timeout_ms=0,
            )
            gate.release()
            await_event(client, root, "source_finished")
            for name in names:
                client.expect(session=name, python="pass")
                client.send(
                    session=name,
                    timeout_ms=0,
                    # fmt: python
                    python=code("""
                        with open("release", "rb", buffering=0) as gate:
                            assert gate.read(1) == b"1"
                        answer = input("x" * 12000 + "> ")
                        """),
                )
                gate.release()
                wait_for_pending_text(endpoint, "input requested:", session=name)
            result = client.send(timeout_ms=0)
            text = result["content"][0]["text"]
            assert result["isError"] and "R cells are unavailable" not in text, text
            assert text.count("[control preview: omitted") == 1, text
            assert text.count("input requested:") == 2, text
            for name in names:
                client.expect(session=name, stdin="done\n")
            transcript = client.finish()
        *prompts, rejected = client.bundle_notices
        for name, notice in zip(names, prompts, strict=True):
            report = (bundle_path(notice) / "session.md").read_text()
            cell = report.split("## Cell 002")[1]
            assert cell.count("input requested:") == int(name != "one"), cell
            assert cell.count("_Output omitted here.") == int(name == "one"), cell
            assert "[session:" not in cell and "[waiting for stdin]" not in cell, cell
        report = (bundle_path(rejected) / "session.md").read_text()
        submission = report.split("## Submission")[1]
        assert submission.count("_Output omitted here.") == 1, report
        assert submission.index("stop('must not execute')") < submission.index(
            "_Output omitted here."
        ), report
        assert RUNNING not in report and "[elapsed:" not in report, report
        compact_previews(client, "x")
        return transcript


@requires(POSIX)
@executions(DIRECT)
def test_restart_collects_a_silent_completion_for_its_original_cell(
    binary: Path, execution: Execution
) -> Transcript:
    with python_control(binary, execution) as (root, client, _):
        client.expect("original\n", python="print('original')")
        with closing(FifoCheckpoint.create(root / "finish")) as gate:
            client.send(
                # fmt: python
                python=code("""
                    with open("finish", "rb", buffering=0) as gate:
                        assert gate.read(1) == b"1"
                    """),
                timeout_ms=0,
            )
            gate.release()
            await_event(
                client, root, "cell_ended", lambda e: e["owner"]["cell_id"] == 2
            )
        client.expect(
            "[done]\n[worker stopped: in-memory state lost]\n"
            "[starting new worker]\nreplacement\n[done]",
            control="restart",
            python="print('replacement')",
        )
        transcript = client.finish()
        original, replacement = [
            (bundle_path(notice) / "session.md").read_text()
            for notice in client.bundle_notices
        ]
        cell = original.split("## Cell 002")[1].split("## ")[0]
        for section in (cell, replacement):
            assert section.count("_Execution ended; completion confirmed._") == 1, (
                section
            )
            assert "[done]" not in section and RUNNING not in section, section
        assert original.count("[worker stopped: in-memory state lost]") == 1, original
        assert "in-memory state lost" not in replacement, replacement
        return normalize_recording(transcript, root)


@requires(POSIX)
@executions(DIRECT)
def test_running_immediate_submission_is_announced_before_restart(
    binary: Path, execution: Execution
) -> Transcript:
    with python_control(binary, execution) as (root, client, endpoint):
        with (
            closing(FifoCheckpoint.create(root / "entered")) as entered,
            ControlClient(endpoint) as control,
        ):
            hidden = control.request(
                op="evaluate",
                language="python",
                code="import threading",
                record=False,
                busy="wait",
                wait_ms=30000,
            )
            assert hidden["result"]["execution_error"] is None, hidden
            immediate = control.start(
                op="evaluate",
                language="python",
                execution="immediate",
                # fmt: python
                code=code("""
                    with open("entered", "wb", buffering=0) as gate:
                        gate.write(b"1")
                    threading.Event().wait()
                    """),
            )
            entered.wait(client=client)
            poll = client.send(session="default", timeout_ms=0)
            assert poll["content"] == [{"type": "text", "text": "\n[idle]"}], poll
            (original,) = client.bundle_notices
            client.expect(
                "[worker stopped: in-memory state lost]\n"
                "[starting new worker]\nreplacement\n[done]",
                control="restart",
                python="print('replacement')",
            )
            assert control.receive(immediate)["error"]["code"] == "execution_failed"
        transcript = client.finish()
        _, replacement = client.bundle_notices
        for filename in ("session.qmd", "session.md"):
            first = (bundle_path(original) / filename).read_text()
            second = (bundle_path(replacement) / filename).read_text()
            assert first.count("threading.Event().wait()") == 1, first
            assert "import threading" not in first + second
            assert (
                "threading.Event().wait()" not in second
                and "print('replacement')" in second
            )
        return normalize_recording(transcript, root)


@requires(POSIX)
@executions(DIRECT)
def test_control_created_bundle_is_announced_to_mcp(
    binary: Path, execution: Execution
) -> Transcript:
    with python_control(binary, execution) as (root, client, endpoint):
        with ControlClient(endpoint) as control:
            result = control.request(
                op="evaluate",
                language="python",
                code="print('created through control')",
                busy="wait",
                wait_ms=30000,
            )
            assert result["result"]["execution_error"] is None, result
            projection = control.request(op="recording")["result"]
            bundle = Path(projection["qmd"]).parent
            assert "created through control" in (bundle / "session.md").read_text()
            assert client.bundle_notices == []
        client.expect("after control\n", python="print('after control')")
        assert len(client.bundle_notices) == 1, client.bundle_notices
        assert bundle_path(client.bundle_notices[0]) == bundle
        return normalize_recording(client.finish(), root)


@requires(POSIX)
@executions(DIRECT)
def test_named_bundle_after_integrator_close(
    binary: Path, execution: Execution
) -> Transcript:
    with python_control(binary, execution) as (root, client, endpoint):
        client.expect("original\n", python="print('original')", session="alpha")
        with ControlClient(endpoint) as control:
            assert control.request(op="close", session="alpha")["result"]["accepted"]
        stopped = "[worker stopped: in-memory state lost]"
        client.expect(
            f"{stopped}\n[stopped]\n[output produced while idle]\n"
            "[starting new worker]\nreplacement\n",
            python="print('replacement')",
            session="alpha",
        )
        transcript = client.finish()
        original, replacement = map(bundle_path, client.bundle_notices)
        assert (original / "session.md").read_text().count(stopped) == 1
        report = (replacement / "session.md").read_text()
        assert "print('replacement')" in report, report
        assert (
            "stopped" not in report and "[output produced while idle]" not in report
        ), report
        return normalize_recording(transcript, root)


@requires(POSIX)
@executions(DIRECT)
def test_hidden_integrator_cells_stay_out_of_bundles(
    binary: Path, execution: Execution
) -> Transcript:
    with python_control(binary, execution) as (root, client, endpoint):
        with ControlClient(endpoint) as control:

            def measure_privately() -> None:
                hidden = control.request(
                    op="evaluate",
                    language="python",
                    code="print('hidden measurement')",
                    record=False,
                    busy="wait",
                    wait_ms=30000,
                )
                assert hidden["result"]["execution_error"] is None, hidden

            measure_privately()
            assert control.request(op="recording")["result"]["qmd"] is None
            client.send(session="default")
            assert not client.bundle_notices
            client.expect("visible\n", python="print('visible')")
            assert len(client.bundle_notices) == 1
            projection = control.request(op="recording")["result"]
            bundle = Path(projection["qmd"]).parent
            assert bundle.name == "session-001", projection
            measure_privately()
        stopped = "[worker stopped: in-memory state lost]"
        client.expect(f"{stopped}\n[starting new worker]\n[idle]", control="restart")
        transcript = client.finish()
        report = (bundle / "session.md").read_text()
        connection = Path(projection["markdown"]).read_text()
        for document in ((bundle / "session.qmd").read_text(), report, connection):
            assert "print('visible')" in document, document
            assert "hidden measurement" not in document, document
        assert "## Cell 001" not in report and "## Cell 002" in report, report
        assert "## Cell 003" not in report, report
        for document in (report, connection):
            assert document.count(stopped) == 1, document
        return normalize_recording(transcript, root)


@requires(POSIX)
@executions(DIRECT)
def test_restart_reports_idle_exit_after_private_cell(
    binary: Path, execution: Execution
) -> Transcript:
    return idle_exit_after_private_cell(binary, execution, control="restart")


@requires(POSIX)
@executions(DIRECT)
def test_next_submission_reports_idle_exit_after_private_cell(
    binary: Path, execution: Execution
) -> Transcript:
    return idle_exit_after_private_cell(binary, execution, python="print('unrun')")


def idle_exit_after_private_cell(
    binary: Path, execution: Execution, **following: str
) -> Transcript:
    with python_control(binary, execution) as (root, client, endpoint):
        client.expect("visible\n", python="print('visible')")
        with ControlClient(endpoint) as control:
            hidden = control.request(
                op="evaluate",
                language="python",
                code="print('private result')",
                record=False,
                busy="wait",
                wait_ms=30000,
            )
            assert hidden["result"]["execution_error"] is None, hidden
        worker = await_event(client, root, "worker_started")
        os.kill(worker["pid"], signal.SIGKILL)
        await_event(client, root, "worker_ended")
        result = client.send(**following)
        transcript = client.finish()
        (notice,) = client.bundle_notices
        bundle = bundle_path(notice)
        report = (bundle / "session.md").read_text()
        assert "unrun" not in report + (bundle / "session.qmd").read_text()
        connection = (bundle.parents[1] / "transcript.md").read_text()
        diagnostics = (
            "[worker terminated by signal 9]\n[worker stopped: in-memory state lost]"
        )
        if "python" in following:
            diagnostics = (
                "[worker sideband read failed: worker sideband closed]\n" + diagnostics
            )
        for text in (result["content"][0]["text"], connection, report):
            assert "private result" not in text, text
            assert diagnostics in text, text
            for message in diagnostics.splitlines():
                assert text.count(message) == 1, text
        return normalize_recording(transcript, root)


@requires(POSIX)
@executions(DIRECT)
def test_private_worker_exit_keeps_only_public_diagnostics(
    binary: Path, execution: Execution
) -> Transcript:
    with python_control(binary, execution) as (root, client, endpoint):
        client.expect("visible\n", python="print('visible')")
        with ControlClient(endpoint) as control:
            hidden = control.request(
                op="evaluate",
                language="python",
                # fmt: python
                code=code("""
                    import os

                    print("private sample", flush=True)
                    os._exit(17)
                    """),
                record=False,
                busy="wait",
                wait_ms=30000,
            )["result"]
            assert (
                hidden["isError"] and "private sample" in hidden["content"][0]["text"]
            )
        client.expect("replacement\n", python="print('replacement')")
        transcript = client.finish()
        original, replacement = map(bundle_path, client.bundle_notices)
        diagnostics = (
            "[worker exited with status 17]\n[worker stopped: in-memory state lost]"
        )
        for path in (original / "session.md", original.parents[1] / "transcript.md"):
            text = path.read_text()
            assert text.count(diagnostics) == 1, text
            assert "private sample" not in text and "os._exit" not in text, text
            assert "worker sideband read failed" not in text, text
        assert "os._exit" not in (original / "session.qmd").read_text()
        report = (replacement / "session.md").read_text()
        assert all(line not in report for line in diagnostics.splitlines()), report
        return normalize_recording(transcript, root)


if __name__ == "__main__":
    run_this_suite(__file__)
