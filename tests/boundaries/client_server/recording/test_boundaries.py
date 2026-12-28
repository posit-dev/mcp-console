"""Recording boundaries exercised through MCP with a gated relay fixture."""

import base64
import json
import os
import sys
import tempfile
from contextlib import ExitStack, contextmanager, closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.recording.test_intervals import events
from support.previews import live_recording_events
from support.normalization import normalize_recording
from support.assertions import tool_text
from support.checkpoints import FifoCheckpoint, wait_for_checkpoint
from support.client import McpClient
from support.control import ControlClient
from support.evidence import compact_text
from support.execution import DIRECT
from support.native import LOADER_VARIABLE, build_interposer
from support.records import Transcript, TranscriptEntry
from support.requirements import NATIVE_FIXTURES, POSIX, requires
from support.suites import run_this_suite


@contextmanager
def capture_relay(binary: Path, mode: str):
    # Keep the control socket within the platform's address limit.
    private = mode.startswith("private_")
    parent = "/tmp" if private else None
    with tempfile.TemporaryDirectory(dir=parent) as directory, ExitStack() as stack:
        root = Path(directory)
        gates = {
            name: stack.enter_context(closing(FifoCheckpoint.create(root / name)))
            for name in (
                "release",
                "drained",
                "evaluating",
                "shutdown",
                "post_sent",
                "launch_sent",
                "acquire",
                "kill-reached-1",
                "kill-release-1",
            )
        }
        fixture = (
            Path(__file__).resolve().parents[3]
            / "fixtures/server_relay/recording_intervals.py"
        )
        environment = {
            **os.environ,
            "TMPDIR": directory,
            "CAPTURE_GATES": directory,
            "CAPTURE_SCENARIO": mode,
        }
        if mode == "late_entry":
            environment.update(
                {
                    LOADER_VARIABLE: str(
                        build_interposer(root, "relay_writer_retirement")
                    ),
                    "MCP_CONSOLE_TEST_WRITER_ROOT": directory,
                    "MCP_CONSOLE_TEST_WRITER_MODE": "aborted_frame",
                }
            )
        control = ("--control-socket", str(root / "control.sock")) if private else ()
        with McpClient(
            binary,
            DIRECT.serve("--worker", str(binary), "--relay", str(fixture), *control),
            environment,
            root,
        ) as client:
            client.transcript.append(
                {"fixture": f"Gated relay: {mode.replace('_', ' ')}."}
            )
            client.initialize_and_list_tools()
            try:
                yield client, root, gates
            finally:
                gates["release"].release()
                gates["acquire"].release()
                gates["drained"].release()
                gates["kill-release-1"].release()


def recording(root: Path) -> Path:
    (path,) = (root / ".agents/console/sessions").iterdir()
    return path


def await_event(
    client: McpClient, root: Path, kind: str, predicate=lambda event: True
) -> dict:
    recordings = root / ".agents/console/sessions"

    def observed():
        paths = list(recordings.glob("*/capture/events.jsonl"))
        if not paths:
            return None
        # Appends can be observed midway through their final JSONL frame.
        lines = paths[0].read_bytes().splitlines(keepends=True)
        recorded = (json.loads(line) for line in lines if line.endswith(b"\n"))
        return next(
            (
                event
                for event in recorded
                if event["event"] == kind and predicate(event)
            ),
            None,
        )

    return wait_for_checkpoint(
        observed,
        f"recorded {kind}",
        root=recordings,
        client=client,
        recursive=True,
        watch_files=lambda: recordings.glob("*/capture/events.jsonl"),
    )


@requires(POSIX)
def test_invalid_completion_does_not_confirm_cell_end(binary: Path) -> Transcript:
    with capture_relay(binary, "invalid_completion") as (client, root, gates):
        prompt = client.send(r="invalid completion", timeout_ms=60000)
        assert (
            tool_text(prompt) == '[input requested: "pending> "]\n[waiting for stdin]'
        ), prompt
        gates["release"].release()
        await_event(
            client, root, "worker_started", lambda event: event["session_id"] == 2
        )
        result = client.send(session="default", timeout_ms=60000)
        text = result["content"][0]["text"]
        assert result["isError"], result
        assert "worker completed with an outstanding input request" in text, text
        transcript = client.finish()
        ended = [
            event for event in events(recording(root)) if event["event"] == "cell_ended"
        ]
        assert len(ended) == 1, ended
        assert ended[0]["completion_confirmed"] is False, ended
        return normalize_recording(transcript, root)


@requires(POSIX)
def test_completion_requires_cell_entry(binary: Path) -> Transcript:
    with capture_relay(binary, "missing_entry") as (client, root, gates):
        failed = client.start_send(r="complete without entry", timeout_ms=60000)
        gates["release"].release()
        client.receive(failed)
        result = failed["result"]
        assert result["isError"], result
        diagnostics = (
            "[worker completed a cell before reporting its start]\n"
            "[worker exited with status 0]\n"
            "[worker stopped: in-memory state lost]"
        )
        assert diagnostics in result["content"][0]["text"]
        transcript = client.finish()
        retained = recording(root)
        report = (retained / "sessions/session-001/session.md").read_text()
        assert report.count(diagnostics) == 1, report
        assert report.index("complete without entry") < report.index(diagnostics), (
            report
        )
        capture = events(retained)
        assert not any(e["event"] in {"cell_started", "cell_ended"} for e in capture)
        assert not list((retained / "capture/sessions").glob("*/cell-*.txt"))
        assert [e["session_id"] for e in capture if e["event"] == "worker_started"] == [
            1,
            2,
        ]
        return normalize_recording(transcript, root)


def outcome_less_retirement(binary: Path, *, interval: str) -> Transcript:
    with capture_relay(binary, f"lost_{interval}_owner") as (client, root, gates):
        if interval == "post":
            assert tool_text(client.send(r="finish a cell")) == "executed cell\n"
        failed = client.start_send(r="lose relay", timeout_ms=60000)
        gates["post_sent"].wait("last old-worker output sent", client=client)
        relative = (
            "capture/sessions/001/cell-001-post.txt"
            if interval == "post"
            else "capture/sessions/001/startup.txt"
        )
        await_event(client, root, "output_text", lambda e: e["path"] == relative)
        log = recording(root) / relative
        assert log.read_text() == "before relay loss\n"
        assert log.stat().st_mode & 0o200
        gates["release"].release()
        gates["launch_sent"].wait(
            "replacement launch after old I/O retired", client=client
        )
        assert log.stat().st_mode & 0o222 == 0
        await_event(
            client,
            root,
            "process_output",
            lambda e: base64.b64decode(e["data"]).endswith(b"\n"),
        )
        diagnostic = b"".join(
            base64.b64decode(e["data"])
            for e in live_recording_events(recording(root))
            if e["event"] == "process_output"
        )
        assert diagnostic == b"replacement launch diagnostic\n", diagnostic
        gates["acquire"].release()
        client.receive(failed)
        assert failed["result"]["isError"], failed
        assert (
            "replacement launch diagnostic\n" in failed["result"]["content"][0]["text"]
        )
        transcript = client.finish()
        retained = recording(root)
        capture = events(retained)
        admitted = [e["call_id"] for e in capture if e["event"] == "source_admitted"]
        settled = [e["call_id"] for e in capture if e["event"] == "source_finished"]
        assert settled == admitted, (admitted, settled)
        assert log.read_text() == "before relay loss\n"
        assert not any(
            e["event"] == "worker_ended" and e["session_id"] == 1 for e in capture
        )
        owners = []
        for event in capture:
            if event["event"] != "tool_result":
                continue
            for part in event["parts"]:
                block = event["result"]["content"][part["block"]]
                if block["type"] == "text":
                    text = block["text"].encode()[part["start"] : part["end"]].decode()
                    if "replacement launch diagnostic" in text:
                        owners.append(part["owner"])
        assert owners == [None], owners
        return normalize_recording(transcript, root)


@requires(POSIX)
def test_relay_loss_finalizes_startup_before_replacement(binary: Path) -> Transcript:
    return outcome_less_retirement(binary, interval="startup")


@requires(POSIX)
def test_relay_loss_finalizes_post_cell_before_replacement(binary: Path) -> Transcript:
    return outcome_less_retirement(binary, interval="post")


def restart_pending(
    client: McpClient, root: Path, pending: TranscriptEntry
) -> Transcript:
    restart = client.start_send(control="restart", timeout_ms=60000)
    client.receive_many([pending, restart])
    interrupted = "[stopped by session restart request before evaluation finished]"
    active = "[active evaluation stopped by session restart request]"
    assert pending["result"]["isError"], pending
    assert interrupted in pending["result"]["content"][0]["text"], pending
    assert active in tool_text(restart["result"]), restart
    transcript = client.finish()
    retained = recording(root)
    source = pending["send"]["r"]
    for path in ("transcript.md", "sessions/session-001/session.md"):
        text = (retained / path).read_text()
        assert text.count(interrupted) == text.count(active) == 1, text
        assert text.index(source) < text.index(interrupted) < text.index(active), text
    return normalize_recording(transcript, root)


@requires(POSIX)
def test_restart_during_automatic_replacement(binary: Path) -> Transcript:
    # Hold the automatic replacement between acquisition and readiness.
    with capture_relay(binary, "interrupted_replacement") as (client, root, _):
        pending = client.start_send(r="crash", timeout_ms=60000)
        await_event(client, root, "worker_started", lambda e: e["session_id"] == 2)
        client.expect(note="Automatic replacement")
        transcript = restart_pending(client, root, pending)
        second = (recording(root) / "sessions/session-002/session.md").read_text()
        assert "Automatic replacement" in second and "crash" not in second, second
        assert "session restart request" not in second, second
        return transcript


@requires(POSIX)
def test_restart_before_entry_after_a_private_cell(binary: Path) -> Transcript:
    # Hold the next public Evaluate before CellStarted so the last output
    # interval still belongs to the private evaluation when restart arrives.
    with capture_relay(binary, "private_before_entry") as (client, root, gates):
        with ControlClient(root / "control.sock") as control:
            hidden = control.request(
                op="evaluate",
                language="r",
                code="private sample",
                record=False,
                busy="wait",
                wait_ms=30000,
            )
            assert hidden["result"]["execution_error"] is None, hidden
        pending = client.start_send(r="public submission", timeout_ms=60000)
        gates["evaluating"].wait("public command received before entry", client=client)
        transcript = restart_pending(client, root, pending)
        retained = recording(root)
        report = (retained / "sessions/session-001/session.md").read_text()
        assert "## Submission" in report and "## Cell" not in report, report
        for text in (report, (retained / "transcript.md").read_text()):
            assert "private sample" not in text, text
        return transcript


@requires(POSIX)
def test_restart_failure_after_a_private_cell(binary: Path) -> Transcript:
    # The relay exits nonzero after a clean worker exit. A real worker
    # cannot choose its launcher's status independently of its own.
    with capture_relay(binary, "private_restart_failure") as (client, root, _):
        client.expect(r="public cell")
        with ControlClient(root / "control.sock") as control:
            hidden = control.request(
                op="evaluate",
                language="r",
                code="hidden source",
                record=False,
                busy="wait",
                wait_ms=30000,
            )
            assert tool_text(hidden["result"]) == "hidden output\n", hidden
        failed = client.send(control="restart")
        diagnostic = "worker launcher exited with status 47"
        assert failed["isError"] and diagnostic in failed["content"][0]["text"], failed
        transcript, stderr = client.finish_with_standard_error(expected_exit_status=1)
        assert stderr == diagnostic + "\n", stderr
        retained = recording(root)
        for path in ("transcript.md", "sessions/session-001/session.md"):
            text = (retained / path).read_text()
            assert "public cell" in text and "hidden" not in text, text
            assert text.count("[worker stopped: in-memory state lost]") == 1, text
            assert text.count(f"[{diagnostic}]") == 1, text
        return normalize_recording(transcript, root) + [
            {"exit_status": 1, "stderr": stderr}
        ]


@requires(POSIX)
def test_omitted_startup_image_before_a_trimmed_cell(binary: Path) -> Transcript:
    # Hold both workers before entry until each initial response has returned.
    with capture_relay(binary, "startup_omission") as (client, root, gates):
        for number, source in enumerate(("head", "tail"), 1):
            client.send(session=source, r=source, timeout_ms=0)
            gates["release"].release()
            await_event(
                client,
                root,
                "cell_ended",
                lambda event, n=number: event["owner"]["session_id"] == n,
            )
        text = tool_text(client.send())
        assert text.count("[output omitted:") == 1 and "1 image" in text, text
        assert "head" * 32 in text and "tail" * 32 in text, text
        transcript = normalize_recording(client.finish(), root)
        report = (recording(root) / "sessions/session-002/session.md").read_text()
        startup, cell = report.split("## Cell 001")
        assert startup.count("_Output omitted here.") == 1, report
        assert cell.count("_Output omitted here.") == 1, report
        assert cell.index("_Output omitted here.") < cell.index("tail" * 32), report
        block = transcript[-1]["result"]["content"][0]
        block["text"] = compact_text(block["text"], "head", "tail")
        return transcript


@requires(POSIX)
def test_report_marks_idle_image_gaps_across_admission(binary: Path) -> Transcript:
    # Split one idle interval exactly at admission, before the next cell enters.
    with capture_relay(binary, "idle_images") as (client, root, gates):
        client.expect(r="first")
        gates["release"].release()
        await_event(client, root, "image_retained")
        result = client.send(r="second")
        before, image = result["content"]
        assert before["text"].count("[output omitted: 2 images") == 1, result
        assert image["type"] == "image" and not result["isError"], result
        transcript = client.finish()
        (report,) = (recording(root) / "sessions").glob("session-*/session.md")
        prior, later = report.read_text().split("![Recorded image]")
        assert prior.count("[output omitted: 2 images") == 1, prior
        assert later.index("_Output omitted here.") < later.index("## Cell 002"), later
        return normalize_recording(transcript, root)


@requires(POSIX)
def test_shared_omission_excludes_private_post_cell_image(binary: Path) -> Transcript:
    # The relay emits a large image after private completion and before
    # the next public cell. Both intervals contribute to one wire notice.
    with capture_relay(binary, "private_image") as (client, root, gates):
        client.expect(r="first")
        with ControlClient(root / "control.sock") as control:
            hidden = control.request(
                op="evaluate",
                language="r",
                code="private plot",
                record=False,
                busy="wait",
                wait_ms=30000,
            )
            assert hidden["result"]["execution_error"] is None, hidden
        gates["release"].release()
        image = await_event(client, root, "image_retained")
        assert (
            image["owner"]["interval"] == "post"
            and image["owner"]["omit_from_projections"]
        ), image
        text = tool_text(client.send(r="second"))
        assert text.count("[output omitted:") == 1 and image["path"] in text, text
        transcript = normalize_recording(client.finish(), root)
        retained = recording(root)
        assert (retained / image["path"]).stat().st_size == image["bytes"]
        bundle = retained / "sessions/session-001"
        assert not list(bundle.rglob("*.png"))
        connection = (retained / "transcript.md").read_text()
        assert connection.count("[output omitted:") == 1, connection
        assert "logs: capture/sessions/001/cell-003.txt]" in connection, connection
        report = (bundle / "session.md").read_text()
        assert report.count("_Output omitted here.") == 1, report
        for doc in (connection, report):
            assert "public tail" in doc and "private plot" not in doc, doc
            assert image["path"] not in doc, doc
        block = transcript[-1]["result"]["content"][0]
        block["text"] = compact_text(block["text"], "x")
        return transcript


@requires(POSIX)
def test_relay_loss_retires_named_report(binary: Path) -> Transcript:
    # The relay vanishes without sending the usual worker exit event.
    with capture_relay(binary, "lost_named_owner") as (client, root, _):
        failed = client.send(session="analysis", r="lose relay", timeout_ms=60000)
        assert failed["isError"], failed
        invalid = client.send(
            session="analysis", requirements={"action": "get", "r": []}
        )
        assert invalid["isError"], invalid
        transcript = client.finish()
        retained = recording(root)
        (report,) = (retained / "sessions").glob("session-*/session.md")
        text = report.read_text()
        assert "lose relay" in text, text
        error = invalid["content"][0]["text"]
        assert error in (retained / "transcript.md").read_text()
        assert error not in text, text
        return normalize_recording(transcript, root)


@requires(NATIVE_FIXTURES, POSIX)
def test_cell_entry_during_retirement_retains_ownership(binary: Path) -> Transcript:
    return late_cell_entry(binary, early_reply=False)


@requires(NATIVE_FIXTURES, POSIX)
def test_late_cell_entry_after_running_reply(binary: Path) -> Transcript:
    return late_cell_entry(binary, early_reply=True)


def late_cell_entry(binary: Path, *, early_reply: bool) -> Transcript:
    with capture_relay(binary, "late_entry") as (client, root, gates):
        active = client.start_send(
            r="enter after retirement", timeout_ms=0 if early_reply else 60000
        )
        if early_reply:
            client.receive(active)
            assert tool_text(active["result"]).endswith(
                "[running; poll with an empty send]"
            )
            assert not client.bundle_notices
        gates["acquire"].release()
        gates["evaluating"].wait("evaluation command received", client=client)
        restart = client.start_send(control="restart", timeout_ms=60000)
        gates["shutdown"].wait("shutdown command received", client=client)
        gates["kill-reached-1"].wait(
            "ordered retirement completed before launcher signal", client=client
        )
        gates["release"].release()
        await_event(client, root, "worker_ended")
        gates["acquire"].release()
        gates["kill-release-1"].release()
        if early_reply:
            client.receive(restart)
        else:
            client.receive_many([active, restart])
        assert "entered during retirement\n" in "".join(
            entry["result"]["content"][0]["text"] for entry in (active, restart)
        ), (active, restart)
        transcript = client.finish()
        retained = recording(root)
        report = (retained / "sessions/session-001/session.md").read_text()
        assert (
            report.index("## Cell 001")
            < report.index("enter after retirement")
            < report.index("entered during retirement")
        ), report
        assert "[active evaluation stopped by session restart request]" in report, (
            report
        )
        assert "[worker stopped: in-memory state lost]" in report, report
        assert "[starting new worker]" not in report, report
        assert (
            retained / "capture/sessions/001/cell-001.txt"
        ).read_text() == "entered during retirement\n"
        boundaries = [
            event
            for event in events(retained)
            if event["event"] in {"cell_started", "cell_ended"}
        ]
        assert [event["event"] for event in boundaries] == [
            "cell_started",
            "cell_ended",
        ], boundaries
        assert boundaries[-1]["completion_confirmed"] is True, boundaries
        (settled,) = [
            event for event in events(retained) if event["event"] == "source_finished"
        ]
        assert settled["call_id"] == boundaries[0]["call_id"] == 1
        assert settled["sequence"] < boundaries[0]["sequence"]
        return normalize_recording(transcript, root)


@requires(POSIX)
def test_worker_exit_finalizes_and_clears_interval_owner(binary: Path) -> Transcript:
    with capture_relay(binary, "ended_owner") as (client, root, gates):
        client.send(r="complete before shutdown", timeout_ms=60000)
        gates["post_sent"].wait("post-cell output sent", client=client)
        # Observe worker exit while its relay remains live. Holding a native
        # retirement signal here would consume the launcher's cleanup deadline.
        await_event(client, root, "worker_ended")
        post = recording(root) / "capture/sessions/001/cell-001-post.txt"
        assert post.read_text() == "post-cell text\n"
        assert post.stat().st_mode & 0o222 == 0
        gates["release"].release()
        event = await_event(client, root, "process_output")
        assert base64.b64decode(event["data"]) == b"after worker exit\n", event
        gates["drained"].release()
        failure = client.send()
        assert failure["isError"], failure
        diagnostics = (
            "[worker sideband read failed: worker sideband closed]\n"
            "[worker exited with status 0]\n"
            "[worker stopped: in-memory state lost]"
        )
        assert failure["content"][0]["text"] == f"after worker exit\n{diagnostics}"
        transcript = client.finish()
        assert post.read_text() == "post-cell text\n"
        report = (recording(root) / "sessions/session-001/session.md").read_text()
        assert "after worker exit" not in report, report
        assert report.count(diagnostics) == 1, report
        assert report.index("## Between cells (after 001)") < report.index(diagnostics)
        wire = [
            json.loads(line)
            for line in (root / "relay-wire.jsonl").read_text().splitlines()
        ]
        emitted = [entry["relay"]["kind"] for entry in wire if "relay" in entry]
        assert emitted[-4:] == [
            "stdout_closed",
            "stderr_closed",
            "worker_sideband_closed",
            "worker_exited",
        ], emitted
        return normalize_recording(transcript, root)


@requires(POSIX)
def test_process_output_omission_references_retained_journal(
    binary: Path,
) -> Transcript:
    with capture_relay(binary, "process_output") as (client, root, gates):
        active = client.start_send(r="silent cell", timeout_ms=60000)
        await_event(
            client,
            root,
            "process_output",
            lambda event: base64.b64decode(event["data"]).endswith(b"process tail\n"),
        )
        gates["release"].release()
        client.receive(active)
        result = active["result"]
        text = tool_text(result)
        assert "[output omitted:" in text, text
        assert "capture/events.jsonl" in text, text
        assert "unavailable" not in text, text
        transcript = client.finish()
        raw = b"".join(
            base64.b64decode(event["data"])
            for event in events(recording(root))
            if event["event"] == "process_output"
        )
        assert raw == b"process head\n" + b"p" * 32768 + b"\nprocess tail\n", len(raw)
        run = recording(root)
        connection = (run / "transcript.md").read_text()
        report = (run / "sessions/session-001/session.md").read_text()
        assert "silent cell" in report, report
        for fragment in ("process head", "[output omitted:", "process tail"):
            assert fragment in connection and fragment not in report, fragment
        return normalize_recording(transcript, root)


if __name__ == "__main__":
    run_this_suite(__file__)
