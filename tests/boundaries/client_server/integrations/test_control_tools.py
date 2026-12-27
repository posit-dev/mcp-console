"""A socket owner answers calls from a live, sandboxed Python session."""

import json
import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.integrations.test_control import wait_for_pending_text
from boundaries.client_server.python.test_without_r import (
    preparation_environment,
    selected_environment,
)
from boundaries.client_server.sql.test_startup import configure
from support.assertions import tool_text
from support.checkpoints import (
    FifoCheckpoint,
    release_fixture_checkpoint,
    wait_for_checkpoint,
)
from support.client import McpClient
from support.control import ControlClient
from support.execution import SANDBOXED, Execution, executions
from support.normalization import code, normalize_python_resolution_error
from support.previews import live_recording_events, recording_events
from support.progress import RUNNING, without_elapsed
from support.records import Transcript, TranscriptWithCompanions
from support.requirements import POSIX, SQL, requires
from support.suites import run_this_suite


class Tools(ControlClient):
    def add(self, name: str, description: str, **fields: Any) -> None:
        reply = self.request(
            op="add_tool", name=name, description=description, **fields
        )
        assert reply.get("result") == {"added": name}, reply

    def call(self, name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        event = json.loads(self.reader.readline(timeout=30))
        assert event == {
            "event": "tool_call",
            "call_id": event["call_id"],
            "evaluation_id": event["evaluation_id"],
            "name": name,
            "args": list(args),
            "kwargs": kwargs,
        }, event
        assert isinstance(event["call_id"], str) and event["call_id"]
        assert isinstance(event["evaluation_id"], int)
        self.transcript.append(event)
        return event

    def reads(self, *paths: str | int) -> list[dict[str, Any]]:
        calls = [json.loads(self.reader.readline(timeout=30)) for _ in paths]
        for call in calls:
            assert call.get("event") == "tool_call" and call["name"] == "read", call
        assert sorted(c["args"] for c in calls) == [[path] for path in sorted(paths)]
        assert len({c["call_id"] for c in calls}) == len(paths)
        assert len({c["evaluation_id"] for c in calls}) == 1
        return calls

    def answer(self, call: dict[str, Any], **result: Any) -> None:
        event = {"event": "tool_result", "call_id": call["call_id"], **result}
        self.socket.sendall(json.dumps(event).encode() + b"\n")
        self.transcript.append(event)

    def oversized_answer(self, call: dict[str, Any]) -> None:
        # Cross the limit by one byte (the newline) so the peer can close
        # without leaving unread input in the socket.
        empty = json.dumps(dict(event="tool_result", call_id=call["call_id"], value=""))
        self.answer(call, value="x" * (1048576 - len(empty)))

    def cancelled(self, *calls: dict[str, Any]) -> None:
        pending = {c["call_id"] for c in calls}
        for _ in calls:
            event = json.loads(self.reader.readline(timeout=30))
            assert event == {"event": "tool_cancel", "call_id": event["call_id"]}, event
            pending.remove(event["call_id"])
            self.transcript.append(event)


@contextmanager
def console(
    binary: Path, execution: Execution, *settings: str, startup: str | None = None
) -> Iterator[tuple[McpClient, Path]]:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="console-tools-") as directory:
        root = Path(directory)
        (root / "python3").symlink_to(sys.executable)
        endpoint = root / "control.sock"
        if startup:
            configure(root, "python", startup)
        with McpClient(
            binary,
            execution.serve("--control-socket", str(endpoint), *settings),
            selected_environment(root),
            root,
        ) as client:
            client.initialize_and_list_tools()
            yield client, endpoint


@requires(POSIX)
@executions(SANDBOXED)
def test_adds_a_tool_before_resuming_the_same_cell(
    binary: Path, execution: Execution
) -> TranscriptWithCompanions:
    with console(binary, execution) as (client, endpoint), Tools(endpoint) as tools:
        assert tools.request(op="create", session="deps")["result"]["session"] == "deps"
        tools.add("find", "Find a tool.", session="deps")
        rejected = tools.request(
            op="add_tool", name="read", description="Wrong session."
        )
        assert rejected["error"]["code"] == "wrong_session", rejected
        client.expect("False\n", python="print('tools' in globals())")
        pending = client.start_send(
            session="deps",
            # fmt: python
            python=code("""
                name = tools.find(query="list issues")
                tools[name](repo="demo")
                """),
        )
        find = tools.call("find", query="list issues")
        update = tools.start(
            op="add_tool",
            session="deps",
            name="list_issues",
            description="List issues for a repository.",
        )
        tools.answer(find, value="list_issues")
        assert tools.receive(update)["result"] == {"added": "list_issues"}
        listing = tools.call("list_issues", repo="demo")
        assert listing["evaluation_id"] == find["evaluation_id"]
        assert listing["call_id"] != find["call_id"]
        tools.answer(listing, value=[42])
        client.receive(pending)
        assert tool_text(pending["result"]) == "[42]\n", pending
        return TranscriptWithCompanions(
            client.finish(), {"control.yaml": tools.transcript}
        )


@requires(POSIX)
@executions(SANDBOXED)
def test_application_tools_without_sql(
    binary: Path, execution: Execution
) -> TranscriptWithCompanions:
    with (
        console(
            binary, execution, "-c", "r.enabled=false", "-c", "sql.enabled=false"
        ) as (client, endpoint),
        Tools(endpoint) as tools,
    ):
        client.expect("1\n", python="1")
        tools.add("read", "Read a file.")
        pending = client.start_send(
            # fmt: python
            python=code("""
                try:
                    tools.read("file")
                except _console.ToolError as error:
                    print(error.code, hasattr(_console, "sql_connection"))
                """),
        )
        tools.answer(
            tools.call("read", "file"), error={"code": "denied", "message": "Denied"}
        )
        client.receive(pending)
        assert tool_text(pending["result"]) == "denied False\n", pending
        return TranscriptWithCompanions(
            client.finish(), {"control.yaml": tools.transcript}
        )


@requires(POSIX, SQL)
@executions(SANDBOXED)
def test_reports_a_lazy_registration_conflict_and_allows_retry(
    binary: Path, execution: Execution
) -> Transcript:
    # fmt: python
    startup = code("""
        import sqlite3

        _console.sql_connection(sqlite3.connect(":memory:"))
        tools = "mine"
        """)
    with (
        console(binary, execution, startup=startup) as (client, endpoint),
        Tools(endpoint) as tools,
    ):
        assert tools.request(op="create", session="deps")["result"]["session"] == "deps"
        tools.add("read", "Read.", session="deps")
        tools.add("find", "Find.", session="deps")
        client.expect(
            "Warning: Python already defines tools. Clear the name and retry with update_tool.\nmine\n",
            session="deps",
            python="print(tools); del tools",
        )
        assert tools.request(
            op="update_tool", session="deps", name="read", description="Read."
        )["result"] == {"updated": "read"}
        client.expect("['find', 'read']\n", session="deps", python="dir(tools)")
        return client.finish()


@requires(POSIX)
@executions(SANDBOXED)
def test_inspects_updates_and_revokes_saved_functions(
    binary: Path, execution: Execution
) -> TranscriptWithCompanions:
    with console(binary, execution) as (client, endpoint), Tools(endpoint) as tools:
        discovery = client.transcript[-1]["result"]
        client.expect(python="tools = 'mine'")
        conflict = tools.request(op="add_tool", name="read", description="Read.")
        assert conflict["error"]["code"] == "name_conflict", conflict
        client.expect("mine\n", python="print(tools); del tools")
        tools.add("read", "Read a file.", metadata={"kind": ["text", None]})
        tools.add("exact-name", "Hyphen.")
        tools.add("__class__", "Collision.")
        duplicate = tools.request(op="add_tool", name="read", description="Duplicate.")
        assert duplicate["error"]["code"] == "tool_exists", duplicate
        malformed = tools.receive(
            tools.start(op="remove_tool", name="read", description="Unexpected."),
            invalid=True,
        )
        assert malformed["error"]["code"] == "invalid_request", malformed
        client.expect(
            # fmt: python
            python=code("""
                import contextlib, io

                alias, saved = tools, tools.read
                assert "read" in dir(tools) and callable(saved)
                assert saved.__doc__ == "Read a file."
                assert saved.metadata == {"kind": ["text", None]}
                assert tools["exact-name"].__doc__ == "Hyphen."
                assert tools["__class__"].__doc__ == "Collision."
                """),
        )
        assert tools.request(
            op="update_tool", name="read", description="Read UTF-8 text."
        )["result"] == {"updated": "read"}
        client.expect(
            # fmt: python
            python=code("""
                assert alias is tools and alias.read.metadata is None
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    help(alias.read)
                assert alias.read.__doc__ == "Read UTF-8 text." in output.getvalue()
                """),
        )
        pending = client.start_send(python="saved('first', encoding=None)")
        first = tools.call("read", "first", encoding=None)
        with Tools(endpoint) as other:
            other.add("more", "Another provider.")
            other.answer(first, value="different owner")
            assert other.request(op="remove_tool", name="read")["error"]["code"] == (
                "unknown_tool"
            )
            refused = other.request(op="update_tool", name="read", description="Bad")
            assert refused["error"]["code"] == "unknown_tool", refused
        assert tools.request(op="remove_tool", name="read")["result"] == {
            "removed": "read"
        }
        assert tools.request(op="remove_tool", name="read")["error"] == {
            "code": "unknown_tool",
            "message": "No tool named read",
        }
        tools.answer(first, value="original")
        client.receive(pending)
        assert tool_text(pending["result"]) == "'original'\n", pending
        client.expect(
            # fmt: python
            python=code("""
                assert "read" not in dir(alias) and not hasattr(alias, "read")


                def check_revoked():
                    try:
                        saved()
                    except _console.ToolError as error:
                        assert error.name == "read" and error.code == "unknown_tool"
                    else:
                        raise AssertionError("saved function is still active")


                check_revoked()
                """),
        )
        tools.add("read", "Replacement.")
        pending = client.start_send(
            # fmt: python
            python=code("""
                check_revoked()
                try:
                    alias.read(path="private")
                except _console.ToolError as error:
                    print(error.name, error.code, error.message)
                """),
        )
        tools.answer(
            tools.call("read", path="private"),
            error={"code": "denied", "message": "Read was not approved"},
        )
        client.receive(pending)
        assert tool_text(pending["result"]) == "read denied Read was not approved\n"
        assert client.request("tools/list")["result"] == discovery
        client.transcript.pop()  # The complete schema already matches the handshake.
        return TranscriptWithCompanions(
            client.finish(), {"control.yaml": tools.transcript}
        )


@requires(POSIX)
@executions(SANDBOXED)
def test_routes_concurrent_calls_and_keeps_large_values_in_python(
    binary: Path, execution: Execution
) -> Transcript:
    with console(binary, execution) as (client, endpoint), Tools(endpoint) as tools:
        tools.add("read", "Read a file.")
        pending = client.start_send(
            # fmt: python
            python=code("""
                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(2) as pool:
                    first = pool.submit(tools.read, "a", flags=[True, None, 1.5])
                    second = pool.submit(tools.read, "b")
                    text = first.result()
                    assert text == "apple\\npear\\n" * 20000
                    print(len(text), second.result())
                """),
        )
        calls = tools.reads("a", "b")
        a, b = sorted(calls, key=lambda call: call["args"])
        assert a["kwargs"] == {"flags": [True, None, 1.5]}
        assert b["kwargs"] == {}
        # An ambiguous result must leave both calls pending. The command
        # after it gives a read checkpoint even if the result is accepted.
        tools.socket.sendall(
            (
                f'{{"event":"tool_result","call_id":"{a["call_id"]}",'
                f'"call_id":"{b["call_id"]}","value":"ambiguous"}}\n'
            ).encode()
        )
        update = tools.start(op="update_tool", name="read", description="Read.")
        rejected = json.loads(tools.reader.readline(timeout=30))
        assert (
            rejected["id"] is None and rejected["error"]["code"] == "invalid_request"
        ), rejected
        assert tools.receive(update)["result"] == {"updated": "read"}
        for call in reversed(calls):
            tools.answer(call, value="apple\npear\n" * 20000 if call is a else None)
        client.receive(pending)
        assert tool_text(pending["result"]) == "220000 None\n", pending
        transcript = client.finish()
        (recording,) = (endpoint.parent / ".agents/console/sessions").iterdir()
        receipts = [
            e["message"]
            for e in recording_events(recording)
            if e["event"] == "protocol"
            and e["message"].get("event") in ("tool_call", "tool_result")
        ]
        assert receipts == [
            {k: v for k, v in c.items() if k not in ("args", "kwargs")} for c in calls
        ] + [{"event": "tool_result", "call_id": c["call_id"]} for c in reversed(calls)]
        return transcript


@requires(POSIX)
@executions(SANDBOXED)
def test_delivers_complete_results_before_disconnect(
    binary: Path, execution: Execution
) -> Transcript:
    with console(binary, execution) as (client, endpoint):
        with Tools(endpoint) as tools:
            tools.add("read", "Read.")
            pending = client.start_send(
                # fmt: python
                python=code("""
                    from concurrent.futures import ThreadPoolExecutor


                    def read(path):
                        try:
                            return tools.read(path)
                        except _console.ToolError as error:
                            return error.code


                    with ThreadPoolExecutor(24) as pool:
                        print(list(pool.map(read, range(24))))
                    """),
            )
            calls = tools.reads(*range(24))
            tools.socket.sendall(
                b'{"event":"tool_result","value":"private malformed"}\n'
            )
            rejected = json.loads(tools.reader.readline(timeout=30))
            assert rejected["error"]["code"] == "invalid_request", rejected
            # Queue more results than can be buffered behind a change waiting
            # for its worker receipt, then disconnect during the last answer.
            lines = [
                '{"id":"2","op":"update_tool","name":"read","description":"Read text."}'
            ]
            for call in calls:
                path = call["args"][0]
                if path != 23:
                    result = dict(
                        event="tool_result", call_id=call["call_id"], value=path
                    )
                    lines.append(json.dumps(result))
            lines.append('{"event":"tool_result","value":"private fragment')
            tools.socket.sendall("\n".join(lines).encode())
        client.receive(pending)
        transcript = client.finish()
        (recording,) = (endpoint.parent / ".agents/console/sessions").iterdir()
        journal = (recording / "capture/events.jsonl").read_text()
        assert "private fragment" not in journal and "private malformed" not in journal
        assert tool_text(pending["result"]) == f"{[*range(23), 'disconnected']}\n", (
            pending
        )
        return transcript


@requires(POSIX)
@executions(SANDBOXED)
def test_polls_once_and_discards_pending_calls_on_disconnect(
    binary: Path, execution: Execution
) -> TranscriptWithCompanions:
    with console(binary, execution) as (client, endpoint):
        client.expect(python="pass")
        with Tools(endpoint) as tools:
            tools.add("read", "Read.")
            running = client.send(python="data = tools.read(); len(data)", timeout_ms=0)
            assert without_elapsed(tool_text(running)) == RUNNING, running
            first = tools.call("read")
            poll = client.start_send()
            assert tools.request(op="remove_tool", name="read")["result"] == {
                "removed": "read"
            }
            tools.add("read", "New read.")
            tools.answer(first, value="pear")
            client.receive(poll)
            assert tool_text(poll["result"]) == "4\n"
            pending = client.start_send(
                # fmt: python
                python=code("""
                    try:
                        tools.read()
                    except _console.ToolError as error:
                        print(error.code, data, "read" in dir(tools))
                    """),
            )
            tools.call("read")
        client.receive(pending)
        assert tool_text(pending["result"]) == "disconnected pear False\n", pending
        client.expect(python="tools = 'mine'")
        with Tools(endpoint) as other:
            rejected = other.request(op="add_tool", name="read", description="New.")
            assert rejected["error"]["code"] == "name_conflict", rejected
        client.expect("'mine'\n", python="tools")
        return TranscriptWithCompanions(
            client.finish(), {"control.yaml": tools.transcript}
        )


@requires(POSIX)
@executions(SANDBOXED)
def test_worker_interrupt_wakes_a_blocked_tool(
    binary: Path, execution: Execution
) -> Transcript:
    with console(binary, execution) as (client, endpoint), Tools(endpoint) as tools:
        tools.add("read", "Read.")
        pending = client.start_send(
            # fmt: python
            python=code("""
                import signal
                from concurrent.futures import ThreadPoolExecutor


                def interrupt():
                    tools.read("signal")
                    signal.raise_signal(signal.SIGINT)


                with ThreadPoolExecutor(2) as pool:
                    background = pool.submit(tools.read, "background")
                    trigger = pool.submit(interrupt)
                    try:
                        tools.read("blocked")
                    except KeyboardInterrupt:
                        print("interrupted")
                    trigger.result()
                    print(background.exception().code)
                """),
        )
        calls = tools.reads("background", "blocked", "signal")
        background, blocked, trigger = sorted(calls, key=lambda call: call["args"])
        tools.answer(trigger, value=None)
        tools.cancelled(blocked, background)
        client.receive(pending)
        assert tool_text(pending["result"]) == "interrupted\ncancelled\n", pending
        return client.finish()


@contextmanager
def resolver_console(
    binary: Path, execution: Execution
) -> Iterator[tuple[McpClient, Path, FifoCheckpoint, Path]]:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="console-tools-") as directory:
        root = Path(directory)
        endpoint = root / "control.sock"
        environment = preparation_environment(root, reuse_cache=True)
        (root / "mode").write_text("interrupt")
        release = root / "interrupt-release"
        os.mkfifo(release)
        with (
            closing(FifoCheckpoint.create(root / "started")) as started,
            McpClient(
                binary,
                execution.serve(
                    "--control-socket",
                    str(endpoint),
                    "-c",
                    "python.managed.resolution=implicit",
                    "-c",
                    "cache=host",
                ),
                environment,
            ) as client,
        ):
            client.initialize_and_list_tools()
            client.expect(python="pass")
            yield client, endpoint, started, release


@requires(POSIX)
@executions(SANDBOXED)
def test_preserves_calls_when_replacement_preparation_is_interrupted(
    binary: Path, execution: Execution
) -> Transcript:
    with resolver_console(binary, execution) as (client, endpoint, started, release):
        with Tools(endpoint) as tools:
            tools.add("read", "Read.")
            running = client.send(python="print(tools.read())", timeout_ms=0)
            assert without_elapsed(tool_text(running)) == RUNNING, running
            call = tools.call("read")
            restart = client.start_send(
                control="restart", requirements={"python": ["py-yaml12"]}
            )
            started.wait("replacement resolver", client=client)
            try:
                interrupt = client.send(control="interrupt", timeout_ms=0)
                assert without_elapsed(tool_text(interrupt)) == RUNNING, interrupt
            finally:
                release_fixture_checkpoint(release, client=client)
            client.receive(restart)
            assert restart["result"]["isError"], restart
            failure = restart["result"]["content"][0]
            failure["text"] = normalize_python_resolution_error(
                failure["text"], "fixture Python resolution interrupted"
            )
            tools.answer(call, value="original")
            client.expect("original\n")
            return client.finish()


@requires(POSIX)
@executions(SANDBOXED)
def test_cancels_a_thread_when_the_resolver_owns_the_interrupt(
    binary: Path, execution: Execution
) -> Transcript:
    with resolver_console(binary, execution) as (client, endpoint, started, release):
        with Tools(endpoint) as tools, ControlClient(endpoint) as control:
            tools.add("read", "Read.")
            pending = client.start_send(
                # fmt: python
                python=code("""
                    from concurrent.futures import ThreadPoolExecutor


                    def read():
                        tools.read("gate")
                        assert tools.read("during") == "ok"
                        tools.read("background")


                    with ThreadPoolExecutor(1) as pool:
                        background = pool.submit(read)
                        tools.read("ready")
                        try:
                            import yaml12
                        except ModuleNotFoundError as error:
                            assert "fixture Python resolution interrupted" in str(error)
                    assert background.exception().code == "cancelled"
                    print(tools.read("after"))
                    """),
            )
            gate, ready = sorted(
                tools.reads("gate", "ready"), key=lambda call: call["args"]
            )
            tools.answer(ready, value=None)
            started.wait("automatic Python resolution", client=client)
            # Only release the background thread once the import is blocked.
            # Both the call and its reply must pass before resolution finishes.
            tools.answer(gate, value=None)
            during = tools.call("read", "during")
            tools.answer(during, value="ok")
            background = tools.call("read", "background")
            assert control.request(
                op="interrupt", evaluation_id=background["evaluation_id"]
            )["result"] == {"accepted": True}
            # Keep the resolver in its signal handler until the pending
            # call is withdrawn, then verify that new calls still work.
            try:
                tools.cancelled(background)
            finally:
                release_fixture_checkpoint(release, client=client)
            tools.answer(tools.call("read", "after"), value="resumed")
            client.receive(pending)
            assert tool_text(pending["result"]) == "resumed\n", pending
            return client.finish()


@requires(POSIX)
@executions(SANDBOXED)
def test_cancels_on_interrupt_cell_exit_and_worker_replacement(
    binary: Path, execution: Execution
) -> TranscriptWithCompanions:
    with (
        console(binary, execution) as (client, endpoint),
        Tools(endpoint) as tools,
        ControlClient(endpoint) as control,
    ):
        client.expect(python="pass")
        tools.add("read", "Read.")
        pending = client.start_send(
            # fmt: python
            python=code("""
                try:
                    tools.read("interrupted")
                except KeyboardInterrupt:
                    print("interrupted")
                """),
        )
        call = tools.call("read", "interrupted")
        assert (
            control.request(op="status")["result"]["evaluation"]["id"]
            == call["evaluation_id"]
        )
        assert control.request(op="interrupt", evaluation_id=call["evaluation_id"])[
            "result"
        ] == {"accepted": True}
        tools.cancelled(call)
        tools.answer(call, value="late")
        client.receive(pending)
        assert tool_text(pending["result"]) == "interrupted\n", pending
        pending = client.start_send(
            # fmt: python
            python=code("""
                import threading


                def background():
                    try:
                        tools.read("background")
                    except _console.ToolError as error:
                        failures.append(error.code)


                failures = []
                thread = threading.Thread(target=background)
                thread.start()
                tools.read("foreground")
                """),
        )
        calls = tools.reads("background", "foreground")
        background, foreground = sorted(calls, key=lambda call: call["args"])
        tools.answer(foreground, value="done")
        tools.cancelled(background)
        client.receive(pending)
        assert tool_text(pending["result"]) == "'done'\n"
        client.expect("['cancelled']\n", python="thread.join(); print(failures)")
        running = client.send(python="tools.read('restart')", timeout_ms=0)
        assert without_elapsed(tool_text(running)) == RUNNING, running
        call = tools.call("read", "restart")
        assert control.request(op="restart")["result"]["accepted"]
        tools.cancelled(call)
        tools.answer(call, value="old")
        client.expect(None, python="assert 'tools' not in globals()")
        tools.add("read", "New worker.")
        pending = client.start_send(python="tools.read('new')")
        new = tools.call("read", "new")
        assert new["call_id"] != call["call_id"]
        tools.answer(call, value="stale")
        tools.answer(new, value="new")
        client.receive(pending)
        assert tool_text(pending["result"]) == "'new'\n", pending
        return TranscriptWithCompanions(
            client.finish(), {"control.yaml": control.transcript}
        )


@requires(POSIX)
@executions(SANDBOXED)
def test_rejects_tool_commands_queued_before_worker_replacement(
    binary: Path, execution: Execution
) -> Transcript:
    with (
        console(binary, execution) as (client, endpoint),
        Tools(endpoint) as tools,
        ControlClient(endpoint) as control,
    ):
        client.expect(python="pass")
        tools.add("read", "Read.")
        running = client.send(python="tools.read('x' * 900000)", timeout_ms=0)
        assert without_elapsed(tool_text(running)) == RUNNING, running
        # Leave the call partially written and fill the reply queue. The
        # journal confirms receipt of the last command before replacement.
        tools.reader.fill()
        rejected = [
            tools.start(op="add_tool", name="", description="Invalid.")
            for _ in range(17)
        ]
        stale = tools.start(op="add_tool", name="stale", description="Old worker.")
        (recording,) = (endpoint.parent / ".agents/console/sessions").iterdir()
        journal = recording / "capture/events.jsonl"

        def received() -> Path | None:
            for event in live_recording_events(recording):
                if (
                    event["event"] == "protocol"
                    and event["direction"] == "integrator_to_server"
                    and event["message"] == stale["request"]
                ):
                    return journal
            return None

        wait_for_checkpoint(
            received, "queued registration", root=journal, client=client
        )
        assert control.request(op="restart")["result"]["accepted"]
        call = tools.call("read", "x" * 900000)
        frames = [
            json.loads(tools.reader.readline(timeout=30))
            for _ in range(len(rejected) + 2)
        ]
        assert [f for f in frames if "event" in f] == [
            {"event": "tool_cancel", "call_id": call["call_id"]}
        ]
        replies = [f for f in frames if "id" in f]
        assert [r["id"] for r in replies] == [
            entry["request"]["id"] for entry in (*rejected, stale)
        ]
        assert all(r["error"]["code"] == "invalid_request" for r in replies[:-1])
        assert replies[-1].get("error", {}).get("code") == "worker_changed", replies[-1]
        client.expect(None, python="assert 'tools' not in globals()")
        tools.add("fresh", "New worker.")
        client.expect("['fresh']\n", python="dir(tools)")
        return client.finish()


@requires(POSIX)
@executions(SANDBOXED)
def test_preserves_nested_values_and_large_integers(
    binary: Path, execution: Execution
) -> Transcript:
    with console(binary, execution) as (client, endpoint), Tools(endpoint) as tools:
        # A valid socket value can exceed the JSON decoder's nesting limit
        # when wrapped in additional worker and relay messages.
        nested = json.loads("[" * 125 + "1" + "]" * 125)
        data = {"number": 2**70 + 1, "items": [[nested]]}
        tools.add("read", "Read.", metadata=data)
        pending = client.start_send(
            # fmt: python
            python=code("""
                import json

                nested = json.loads("[" * 125 + "1" + "]" * 125)
                value = tools.read(nested, number=2**70 + 1)
                assert value == tools.read.metadata == {"number": 2**70 + 1, "items": [[nested]]}
                """),
        )
        tools.answer(tools.call("read", nested, number=2**70 + 1), value=data)
        client.receive(pending)
        assert tool_text(pending["result"]) == "[done]", pending
        transcript = client.finish()
        (recording,) = (endpoint.parent / ".agents/console/sessions").iterdir()
        registration = next(
            e["message"]
            for e in recording_events(recording)
            if e["event"] == "protocol" and e["direction"] == "integrator_to_server"
        )
        assert registration["metadata"] == data
        return transcript


@requires(POSIX)
@executions(SANDBOXED)
def test_rejects_non_json_arguments_and_oversized_frames(
    binary: Path, execution: Execution
) -> Transcript:
    with console(binary, execution) as (client, endpoint), Tools(endpoint) as tools:
        tools.add("read", "Read.")
        tools.socket.sendall(
            b'{"id":"duplicate","op":"update_tool","name":"read",'
            b'"description":"Changed","description":"Again"}\n'
        )
        rejected = json.loads(tools.reader.readline(timeout=30))
        assert rejected["error"]["code"] == "invalid_request", rejected
        client.expect("'Read.'\n", python="tools.read.__doc__")
        client.expect(
            "TypeError\nTypeError\nValueError\nmessage_too_large\n",
            # fmt: python
            python=code("""
                for argument in (b"bytes", [{1: "key"}], float("nan"), "x" * 1048576):
                    try:
                        tools.read(argument)
                    except (TypeError, ValueError) as error:
                        print(type(error).__name__)
                    except _console.ToolError as error:
                        print(error.code)
                """),
        )
        pending = client.start_send(
            # fmt: python
            python=code("""
                for path in ("malformed", "array", "large"):
                    try:
                        tools.read(path)
                    except _console.ToolError as error:
                        print(error.code)
                """),
        )
        tools.answer(tools.call("read", "malformed"), value=None, error={})
        tools.answer(tools.call("read", "array"), error=["denied", "Reason"])
        call = tools.call("read", "large")
        tools.oversized_answer(call)
        rejected = json.loads(tools.reader.readline(timeout=30))
        assert (
            rejected["id"] is None and rejected["error"]["code"] == "message_too_large"
        )
        client.receive(pending)
        assert tool_text(pending["result"]) == (
            "invalid_result\ninvalid_result\nmessage_too_large\n"
        ), pending
        return client.finish()


@requires(POSIX)
@executions(SANDBOXED)
def test_queued_calls_precede_the_removal_reply(
    binary: Path, execution: Execution
) -> Transcript:
    with console(binary, execution) as (client, endpoint), Tools(endpoint) as tools:
        tools.add("read", "Read.")
        pending = client.start_send(
            # fmt: python
            python=code("""
                from concurrent.futures import ThreadPoolExecutor, as_completed

                with ThreadPoolExecutor(65) as pool:
                    first = pool.submit(tools.read, "first")
                    tools.read("start")
                    batch = [pool.submit(tools.read, "queued") for _ in range(64)]
                    busy = next(as_completed(batch))
                    assert busy.exception().code == "busy"
                    print("full", flush=True)
                    first.result()
                    assert "read" not in dir(tools)
                    print("removed", flush=True)
                    print(sum(f.result() for f in batch if f is not busy))
                """),
        )
        first, start = sorted(tools.reads("first", "start"), key=lambda c: c["args"])
        # Hold a large reply in the socket while calls fill the 64 slots.
        update = tools.start(
            id="x" * 900000, op="update_tool", name="read", description="Read."
        )
        tools.reader.fill()
        tools.answer(start, value=None)
        wait_for_pending_text(endpoint, "full")
        removal = tools.start(op="remove_tool", name="read")
        # The following result proves the removal reply is already queued.
        tools.answer(first, value=None)
        wait_for_pending_text(endpoint, "removed")
        assert tools.receive(update)["result"] == {"updated": "read"}
        calls = tools.reads(*(["queued"] * 63))
        assert tools.receive(removal)["result"] == {"removed": "read"}
        for call in calls:
            tools.answer(call, value=1)
        client.receive(pending)
        assert tool_text(pending["result"]) == "full\nremoved\n63\n", pending
        return client.finish()


@requires(POSIX)
@executions(SANDBOXED)
def test_drains_replies_and_discards_unsent_calls_during_a_blocked_write(
    binary: Path, execution: Execution
) -> Transcript:
    with console(binary, execution) as (client, endpoint), Tools(endpoint) as tools:
        tools.add("read", "Read.")
        pending = client.start_send(
            # fmt: python
            python=code("""
                from concurrent.futures import ThreadPoolExecutor, as_completed


                def read(path):
                    try:
                        return tools.read(path)
                    except _console.ToolError as error:
                        return error.code


                pool = ThreadPoolExecutor(65)
                batch = [pool.submit(read, str(i)) for i in range(18)]
                tools.read("start")
                writing = pool.submit(read, "x" * 900000)
                print(sum(len(f.result()) for f in batch))
                queued = [pool.submit(read, "queued") for _ in range(64)]
                print(next(as_completed(queued)).result())
                """),
        )
        calls = tools.reads(*map(str, range(18)), "start")
        start = next(call for call in calls if call["args"] == ["start"])
        calls.remove(start)
        tools.answer(start, value=None)
        # Leave the large outbound call in progress while sending more
        # answers than fit in the inbound queue, including a large final one.
        tools.reader.fill()
        for call in calls[:-1]:
            tools.answer(call, value="")
        tools.answer(calls[-1], value="y" * 900000)
        # Reaching the limit proves that the other calls were submitted
        # before the cell exited. Only the one being written can reach us.
        client.receive(pending)
        assert tool_text(pending["result"]) == "900000\nbusy\n", pending
        tools.cancelled(tools.call("read", "x" * 900000))
        assert tools.request(op="remove_tool", name="read")["result"] == {
            "removed": "read"
        }
        client.expect(
            # fmt: python
            python=code("""
                pool.shutdown()
                assert writing.result() == "cancelled"
                assert sum(f.result() == "cancelled" for f in queued) == 63
                """),
        )
        return client.finish()


@requires(POSIX)
@executions(SANDBOXED)
def test_does_not_append_an_error_to_a_partial_call(
    binary: Path, execution: Execution
) -> Transcript:
    with console(binary, execution) as (client, endpoint), Tools(endpoint) as tools:
        tools.add("read", "Read.")
        pending = client.start_send(
            # fmt: python
            python=code("""
                from concurrent.futures import ThreadPoolExecutor


                def read(path):
                    try:
                        return tools.read(path)
                    except _console.ToolError as error:
                        return error.code


                with ThreadPoolExecutor(1) as pool:
                    first = pool.submit(read, "first")
                    tools.read("start")
                    print(read("x" * 900000), first.result())
                """),
        )
        first, start = sorted(
            tools.reads("first", "start"), key=lambda call: call["args"]
        )
        tools.answer(start, value=None)
        # Observe the beginning of the large call, then leave its write
        # blocked until the worker has seen the size failure.
        tools.reader.fill()
        tools.oversized_answer(first)
        client.receive(pending)
        assert (
            tool_text(pending["result"]) == "message_too_large message_too_large\n"
        ), pending
        wire = tools.reader.read()
        assert wire
        for line in wire.splitlines(keepends=True):
            if line.endswith("\n"):
                json.loads(line)
            else:
                assert "message_too_large" not in line
        return client.finish()


if __name__ == "__main__":
    run_this_suite(__file__)
