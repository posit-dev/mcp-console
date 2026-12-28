"""Session QMDs preserve journal prose across worker acquisition and restart."""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.python.test_without_r import selected_environment
from boundaries.client_server.recording.test_intervals import events
from support.assertions import last_result_text, wait_for_worker_ready
from support.bundles import bundle_path, normalize_bundle_locations
from support.client import McpClient
from support.discovery import discovery_environment
from support.execution import DIRECT, RUNTIME, Execution, executions
from support.normalization import normalize_recording
from support.r import r_test_environment
from support.records import Transcript
from support.requirements import R, command, requires


def assert_once_in_order(document: str, parts: list[str]) -> None:
    assert all(document.count(part) == 1 for part in parts), document
    positions = [document.index(part) for part in parts]
    assert positions == sorted(positions), document


@executions(RUNTIME)
def test_notes_keep_their_named_session_before_acquisition(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        workspace = Path(directory)
        if os.name != "nt":
            (workspace / "python3").symlink_to(sys.executable)
        pending = "Record beta's question before starting its worker."
        alpha = "Alpha has completed its baseline."
        beta = "Run beta's initial measurement."
        default = "The default measurement is complete."
        with McpClient(
            binary, execution.serve(), selected_environment(workspace), workspace
        ) as client:
            client.initialize_and_list_tools()
            client.expect("default\n", python="print('default')")
            (default_notice,) = client.bundle_notices
            client.expect(note=pending, session="beta")
            assert client.bundle_notices == [default_notice]
            client.expect("alpha\n", python="print('alpha')", session="alpha")
            client.expect("beta\n", python="print('beta')", note=beta, session="beta")
            client.expect(note=alpha, session="alpha")
            client.expect(note=default)
            transcript = client.finish()

        (recording,) = (workspace / ".agents/console/sessions").iterdir()
        workers = [e for e in events(recording) if e["event"] == "worker_started"]
        expected = {"default": [default], "alpha": [alpha], "beta": [pending, beta]}
        assert [e.get("session", "default") for e in workers] == list(expected), workers
        for (name, notes), worker, notice in zip(
            expected.items(), workers, client.bundle_notices, strict=True
        ):
            bundle = recording / f"sessions/session-{worker['session_id']:03}"
            assert bundle_path(notice).samefile(bundle), notice
            for filename in ("session.qmd", "session.md"):
                document = (bundle / filename).read_text()
                for note in [pending, alpha, beta, default]:
                    assert document.count(note) == int(note in notes), (name, document)
                for session in expected:
                    assert (f"print('{session}')" in document) == (session == name), (
                        document
                    )
        return normalize_recording(transcript, workspace)


@executions(RUNTIME)
def test_notes_follow_cells_across_restart(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        workspace = Path(directory)
        if os.name != "nt":
            (workspace / "python3").symlink_to(sys.executable)
        before = "## First measurement\n\nRecord the initial value."
        first = "Use the original worker for the baseline."
        conclusion = "The baseline is ready; this concludes the first session."
        replacement = "## Follow-up\n\nRepeat with a fresh worker."
        ending = "The follow-up is complete."
        first_source = "print('original')"
        next_source = "print('replacement')"
        with McpClient(
            binary,
            execution.serve(),
            selected_environment(workspace),
            current_directory=workspace,
        ) as client:
            client.initialize_and_list_tools()
            wait_for_worker_ready(
                client, "worker acquired before the initial journal note"
            )
            client.expect(note=before)
            (recording,) = (workspace / ".agents/console/sessions").iterdir()
            (notice,) = client.bundle_notices
            bundle = recording / "sessions/session-001"
            assert bundle_path(notice).samefile(bundle), notice
            for filename in ("session.qmd", "session.md"):
                note_only = (bundle / filename).read_text(encoding="utf-8")
                assert note_only.count(before) == 1, note_only
                assert "```{" not in note_only, note_only
            client.expect("original\n", python=first_source, note=first)
            client.expect(note=conclusion)
            original_parts = [before, first, first_source, conclusion]
            for filename in ("session.qmd", "session.md"):
                document = (bundle / filename).read_text(encoding="utf-8")
                assert_once_in_order(document, original_parts)
            client.expect(
                "[worker stopped: in-memory state lost]\n"
                "[starting new worker]\nreplacement\n[done]",
                control="restart",
                python=next_source,
                note=replacement,
            )
            client.expect(note=ending)
            transcript = client.finish()

        documents = sorted((recording / "sessions").glob("session-*/session.qmd"))
        assert [path.parent.name for path in documents] == [
            "session-001",
            "session-002",
        ], documents
        original, restarted = [path.read_text(encoding="utf-8") for path in documents]
        restarted_parts = [replacement, next_source, ending]
        for document, parts, excluded in (
            (original, original_parts, restarted_parts),
            (restarted, restarted_parts, original_parts),
        ):
            assert_once_in_order(document, parts)
            assert all(part not in document for part in excluded), document
        assert original.endswith(conclusion + "\n\n"), original
        assert restarted.endswith(ending + "\n\n"), restarted
        return normalize_recording(transcript, workspace)


@requires(R, command("rustc"))
def test_notes_keep_request_order_while_source_waits_for_discovery(
    binary: Path,
) -> Transcript:
    r_environment, _ = r_test_environment()
    with (
        tempfile.TemporaryDirectory() as directory,
        discovery_environment(r_home=Path(r_environment["R_HOME"])) as (
            environment,
            discovery,
        ),
    ):
        workspace = Path(directory)
        before = "Record the question before the worker starts."
        accompanying = "Compute the initial answer."
        after = "The cell is queued; retain this observation after its source."
        with McpClient(
            binary, DIRECT.serve(), environment, current_directory=workspace
        ) as client:
            try:
                client.transcript.append(
                    {
                        "scenario": "Notes retain request order while a source cell awaits its worker.",
                        "fixture": "A gated R discovery probe holds worker acquisition until both the cell and a later standalone note have returned.",
                    }
                )
                discovery.wait("runtime discovery is blocked before worker acquisition")
                client.initialize_and_list_tools()
                first = client.start_send(note=before)
                client.receive(first, raw=True)
                notice, done = first["result"]["content"]
                assert done == {"type": "text", "text": "[done]"}
                assert notice["_meta"] == {"mcp-console/session-bundle": True}
                bundle = bundle_path(notice["text"])
                notice["text"] = normalize_bundle_locations(notice["text"])
                # The second probe can acquire a worker before the first one.
                client.expect("[1] 21\n", r="21L", session="alpha")
                (alpha_notice,) = client.bundle_notices
                assert not bundle.exists()
                pending = client.send(r="42L", note=accompanying, timeout_ms=0)
                assert not pending.get("isError"), pending
                assert last_result_text(client).endswith(
                    "[running; poll with an empty send]"
                ), pending
                client.expect(note=after)
                discovery.release()
                client.expect("[1] 42\n")
                transcript = client.finish()
                assert client.bundle_notices == [alpha_notice]
            finally:
                discovery.release()

        (recording,) = (workspace / ".agents/console/sessions").iterdir()
        capture = events(recording)
        workers = [e for e in capture if e["event"] == "worker_started"]
        assert [(e.get("session", "default"), e["session_id"]) for e in workers] == [
            ("alpha", 2),
            ("default", 1),
        ]
        alpha = bundle_path(alpha_notice)
        assert alpha == recording.resolve() / "sessions/session-002"
        for name in ("session.qmd", "session.md"):
            document = (alpha / name).read_text()
            assert "21L" in document and before not in document, document
            assert "21L" not in (bundle / name).read_text()
        calls = [event for event in capture if event["event"] == "tool_call"]
        source_call = next(
            event for event in calls if event["request"]["arguments"].get("r") == "42L"
        )
        later_note = next(
            event
            for event in calls
            if event["request"]["arguments"].get("note") == after
        )
        association = next(
            event
            for event in capture
            if event["event"] == "source_associated"
            and event["call_id"] == source_call["call_id"]
        )
        assert later_note["sequence"] < association["sequence"], capture
        assert bundle == recording.resolve() / "sessions/session-001"
        quarto = (bundle / "session.qmd").read_text(encoding="utf-8")
        parts = [before, accompanying, "```{r}\n#| error: true\n42L\n```", after]
        assert_once_in_order(quarto, parts)
        report = (bundle / "session.md").read_text()
        assert_once_in_order(report, [before, accompanying, "42L", after])
        return normalize_recording(transcript, workspace)
