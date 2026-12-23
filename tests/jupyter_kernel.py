#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["jupyter-client>=8,<9", "matplotlib", "duckdb", "psutil>=7,<8"]
# ///
"""Public Jupyter acceptance checks; no Console-specific client messages.

Run after building: uv run tests/jupyter_kernel.py --binary target/release/mcp-console
Use --language python to run just the Python protocol/lifecycle checks.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from queue import Empty
from textwrap import dedent as code
from typing import Any

import jupyter_client
import psutil
import zmq
from jupyter_client import BlockingKernelClient
from jupyter_client.connect import write_connection_file

from support.checkpoints import wait_for_checkpoint


class Kernel:
    def __init__(
        self,
        binary: Path,
        language: str,
        root: Path,
        configuration: dict[str, Any] | None = None,
    ) -> None:
        self.root = root
        self.connection = root / "connection.json"
        write_connection_file(str(self.connection), key=b"console-jupyter-test")
        config = root / "console.json"
        config.write_text(
            json.dumps(
                {
                    "cache": "host",
                    "python": sys.executable,
                    "r": {"packages": [], "vanilla": True},
                }
                | (configuration or {})
            )
        )
        self.log = (root / "kernel.log").open("w+")
        self.process = subprocess.Popen(
            [
                str(binary),
                "kernel",
                "--jupyter-python",
                sys.executable,
                "--language",
                language,
                "--connection-file",
                str(self.connection),
                "--config-file",
                str(config),
                "--no-sandbox",
            ],
            cwd=root,
            env=os.environ | {"MCP_CONSOLE_HOME": str(root / "console-home")},
            start_new_session=os.name == "posix",
            stdin=subprocess.DEVNULL,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )
        self.client = self.connect()

    def connect(self, *, wait_ready: bool = True) -> BlockingKernelClient:
        client = BlockingKernelClient(connection_file=str(self.connection))
        client.load_connection_file()
        client.start_channels()
        try:
            if wait_ready:
                client.wait_for_ready(timeout=30)
        except BaseException:
            client.stop_channels()
            self.close()
            raise
        return client

    def close(self) -> None:
        if hasattr(self, "client"):
            self.client.stop_channels()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.log.seek(0)
        log = self.log.read()
        self.log.close()
        if log and self.process.returncode:
            print(log, file=sys.stderr)

    def reply(self, request: str, *, control: bool = False) -> dict[str, Any]:
        receive = self.client.get_control_msg if control else self.client.get_shell_msg
        deadline = time.monotonic() + 120
        while True:
            message = receive(timeout=max(0, deadline - time.monotonic()))
            if message["parent_header"].get("msg_id") == request:
                return message

    def until_idle(self, request: str) -> list[dict[str, Any]]:
        messages = []
        deadline = time.monotonic() + 120
        while True:
            message = self.client.get_iopub_msg(
                timeout=max(0, deadline - time.monotonic())
            )
            if message["parent_header"].get("msg_id") != request:
                continue
            messages.append(message)
            if message["msg_type"] == "status" and message["content"] == {
                "execution_state": "idle"
            }:
                return messages

    def collect(
        self,
        request: str,
        prefix: list[dict[str, Any]] | None = None,
        *,
        control: bool = False,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        messages = (prefix or []) + self.until_idle(request)
        assert messages[0]["msg_type"] == "status", messages
        assert [m["content"] for m in messages if m["msg_type"] == "status"] == [
            {"execution_state": "busy"},
            {"execution_state": "idle"},
        ], messages
        return self.reply(request, control=control)["content"], messages

    def execute(
        self, code: str, **flags: Any
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        request = self.client.execute(code, **flags)
        reply, messages = self.collect(request)
        inputs = [m["content"] for m in messages if m["msg_type"] == "execute_input"]
        if not flags.get("silent", False):
            assert inputs == [
                {"code": code, "execution_count": reply["execution_count"]}
            ], inputs
        return reply, messages

    def control(self, kind: str, content: dict[str, Any]) -> dict[str, Any]:
        message = self.client.session.msg(kind, content)
        self.client.control_channel.send(message)
        return self.reply(message["header"]["msg_id"], control=True)["content"]

    def shutdown(self, *, restart: bool) -> str:
        request = self.client.shutdown(restart=restart)
        assert self.reply(request, control=True)["content"] == {
            "status": "ok",
            "restart": restart,
        }
        assert self.process.wait(timeout=30) == 0
        journals = list(
            (self.root / "console-home").glob("sessions/*/capture/events.jsonl")
        )
        assert journals, "execution did not create a recording"
        for journal in journals:
            events = [json.loads(line) for line in journal.read_text().splitlines()]
            assert events[-1]["event"] == "recording_ended", events[-3:]
        return request


def text(messages: list[dict[str, Any]]) -> str:
    return "".join(
        message["content"]["text"]
        for message in messages
        if message["msg_type"] == "stream"
    )


def results(messages: list[dict[str, Any]]) -> list[str]:
    return [
        message["content"]["data"]["text/plain"]
        for message in messages
        if message["msg_type"] == "execute_result"
    ]


def assert_error(
    reply: dict[str, Any], messages: list[dict[str, Any]], name: str | None = None
) -> None:
    assert reply["status"] == "error", reply
    assert reply["ename"] and isinstance(reply["evalue"], str), reply
    assert isinstance(reply["traceback"], list), reply
    if name is not None:
        assert reply["ename"] == name, reply
    errors = [m["content"] for m in messages if m["msg_type"] == "error"]
    assert errors == [{key: reply[key] for key in ("ename", "evalue", "traceback")}], (
        errors
    )


def python_checks(kernel: Kernel) -> None:
    reply, output = kernel.execute("42")
    assert reply["status"] == "ok" and results(output) == ["42"], (reply, output)
    assert text(output) == "", output
    result = next(m["content"] for m in output if m["msg_type"] == "execute_result")
    assert result["execution_count"] == reply["execution_count"], result
    reply, output = kernel.execute("answer = 6 * 7\nprint(answer)")
    assert reply["status"] == "ok" and text(output) == "42\n", (reply, output)
    count = reply["execution_count"]
    reply, output = kernel.execute("print(answer)", store_history=False)
    assert reply["status"] == "ok" and reply["execution_count"] == count, reply
    assert text(output) == "42\n", output
    reply, output = kernel.execute("print('hidden')", silent=True)
    assert reply["status"] == "ok" and reply["execution_count"] == count, reply
    assert [m["msg_type"] for m in output] == ["status", "status"], output
    reply, output = kernel.execute("raise ValueError('hidden error')", silent=True)
    assert reply["status"] == "error" and reply["ename"] == "ValueError", reply
    assert reply["execution_count"] == count, reply
    assert [m["msg_type"] for m in output] == ["status", "status"], output
    history = kernel.reply(
        kernel.client.history(hist_access_type="tail", n=10, output=False)
    )["content"]
    assert history["status"] == "ok", history
    assert [entry[1:] for entry in history["history"]] == [
        [1, "42"],
        [2, "answer = 6 * 7\nprint(answer)"],
    ], history
    for bounds in ({"stop": 3}, {"stop": None}, {}):
        selected = kernel.reply(
            kernel.client.history(
                hist_access_type="range", session=0, start=2, **bounds
            )
        )["content"]
        assert selected == {"status": "ok", "history": history["history"][1:]}, selected
    reply, output = kernel.execute(
        # fmt: python
        code("""
            repr_calls = 0


            class Result:
                def __repr__(self):
                    global repr_calls
                    repr_calls += 1
                    return "value"


            value = Result()
            value
            """)
    )
    assert reply["status"] == "ok" and results(output) == ["value"], (reply, output)
    reply, output = kernel.execute("print(repr_calls, _ is value)")
    assert reply["status"] == "ok" and text(output) == "1 True\n", (reply, output)
    reply, output = kernel.execute(
        "import sys\nsys.displayhook = lambda value: print('custom', value)\n41"
    )
    assert reply["status"] == "ok" and text(output) == "custom 41\n", (reply, output)
    assert results(output) == [], output
    assert kernel.execute("sys.displayhook = sys.__displayhook__")[0]["status"] == "ok"
    reply, output = kernel.execute(
        "import io\nsaved_stdout = sys.stdout\ncapture = io.StringIO()\nsys.stdout = capture\n42"
    )
    assert reply["status"] == "ok" and text(output) == "" and results(output) == [], (
        reply,
        output,
    )
    reply, output = kernel.execute(
        "sys.stdout = saved_stdout\nprint(repr(capture.getvalue()))"
    )
    assert reply["status"] == "ok" and text(output) == "'42\\n'\n", (reply, output)
    reply, output = kernel.execute("import sys\nprint('diagnostic', file=sys.stderr)")
    assert reply["status"] == "ok" and "diagnostic\n" in text(output), (reply, output)
    assert any(m["content"].get("name") == "stderr" for m in output), output
    # These direct file-descriptor writes bypass Python's managed streams and
    # exceed native preview budgets. Jupyter must receive every byte.
    reply, output = kernel.execute(
        # fmt: python
        code("""
            import os

            stdout_payload = b"O" * 20000 + b"\\n"
            stderr_payload = b"E" * 20000 + b"\\n"
            stdout_written = os.write(1, stdout_payload)
            stderr_written = os.write(2, stderr_payload)
            """)
    )
    assert reply["status"] == "ok", reply
    for name, expected in (
        ("stdout", "O" * 20000 + "\n"),
        ("stderr", "E" * 20000 + "\n"),
    ):
        observed = "".join(
            message["content"]["text"]
            for message in output
            if message["msg_type"] == "stream" and message["content"]["name"] == name
        )
        assert observed == expected, (
            name,
            len(observed),
            observed[:100],
            observed[-100:],
        )
    reply, output = kernel.execute(
        "print('keep', file=sys.stderr)\nraise ValueError('fixture')"
    )
    assert_error(reply, output, "ValueError")
    assert reply["evalue"] == "fixture" and reply["traceback"], reply
    assert text(output) == "keep\n", output

    reply, output = kernel.execute("raise ValueError('é' * 600000)")
    assert_error(reply, output, "ValueError")
    assert reply["evalue"].startswith("é" * 14000)
    assert reply["evalue"].endswith("[structured error truncated]")
    assert reply["traceback"][-1].startswith("ValueError: é")
    assert reply["traceback"][-1].endswith("[structured error truncated]")
    diagnostic = reply["ename"] + reply["evalue"] + "".join(reply["traceback"])
    assert len(diagnostic.encode()) <= 1024 * 1024

    # One write larger than the live queue is deterministic even with a
    # fast reader. A silent request bypasses that queue.
    oversized = "written = sys.stdout.write('x' * (17 * 1024 * 1024))"
    assert kernel.execute(oversized, silent=True)[0]["status"] == "ok"
    reply, output = kernel.execute(oversized)
    assert_error(reply, output, "OutputLimitExceeded")
    # The default interactive client prints just the traceback.
    assert reply["traceback"] == [f"OutputLimitExceeded: {reply['evalue']}"]

    # Keep the worker blocked while checking for a premature execution reply.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(120)
        request = kernel.client.execute(
            "import socket\n"
            f"with socket.create_connection({listener.getsockname()!r}) as gate:\n"
            "    gate.recv(1)\n"
            "print('released')"
        )
        connection, _ = listener.accept()
        with connection:
            try:
                unexpected = kernel.client.get_shell_msg(timeout=2.2)
            except Empty:
                pass
            else:
                raise AssertionError(f"unfinished execution replied: {unexpected}")
            connection.sendall(b"x")
        reply, output = kernel.collect(request)
        assert reply["status"] == "ok" and text(output) == "released\n", (reply, output)
    reply, output = kernel.execute(
        "import matplotlib.pyplot as plt\nplt.plot([1, 2])\nplt.show()"
    )
    assert reply["status"] == "ok", reply
    images = [
        m["content"]["data"]["image/png"]
        for m in output
        if m["msg_type"] == "display_data"
    ]
    assert images and base64.b64decode(images[0]).startswith(b"\x89PNG\r\n\x1a\n"), (
        output
    )

    reply, output = kernel.execute(
        code("""
            def fail_plot(*args, **kwargs):
                raise RuntimeError("plot failed")

            figure = plt.figure()
            figure.savefig = fail_plot
            plt.show()
            raise ValueError("later error")
            """)
    )
    assert_error(reply, output, "RuntimeError")
    assert reply["evalue"] == "plot failed"
    assert text(output).endswith("ValueError: later error\n")
    assert "plot failed" not in text(output)

    request = kernel.client.execute(
        "name = input('name> ')\nempty = input('empty> ')\nprint(repr((name, empty)))",
        allow_stdin=True,
    )
    prompt = kernel.client.get_stdin_msg(timeout=120)
    assert prompt["parent_header"]["msg_id"] == request, prompt
    assert prompt["content"] == {"prompt": "name> ", "password": False}, prompt
    kernel.client.input("café")
    prompt = kernel.client.get_stdin_msg(timeout=120)
    assert prompt["parent_header"]["msg_id"] == request, prompt
    assert prompt["content"] == {"prompt": "empty> ", "password": False}, prompt
    kernel.client.input("")
    reply, output = kernel.collect(request)
    assert reply["status"] == "ok" and "('café', '')\n" in text(output), (reply, output)

    request = kernel.client.execute("input('eof> ')", allow_stdin=True)
    prompt = kernel.client.get_stdin_msg(timeout=120)
    assert prompt["parent_header"]["msg_id"] == request, prompt
    kernel.client.input("\x04")
    assert_error(*kernel.collect(request), "EOFError")

    reply, output = kernel.execute("input('forbidden> ')", allow_stdin=False)
    assert_error(reply, output, "StdinNotImplementedError")
    assert not kernel.client.stdin_channel.msg_ready()
    handled = "try:\n    input()\nexcept RuntimeError:\n    pass\n"
    assert kernel.execute(handled, allow_stdin=False)[0]["status"] == "ok"
    assert_error(
        *kernel.execute(handled + "raise ValueError('later')", allow_stdin=False),
        "ValueError",
    )
    reply, output = kernel.execute("print(answer)")
    assert reply["status"] == "ok" and text(output) == "42\n", (reply, output)

    request = kernel.client.execute(
        "print('interrupt-ready', flush=True)\nwhile True:\n    pass"
    )
    prefix = []
    while "interrupt-ready\n" not in text(prefix):
        message = kernel.client.get_iopub_msg(timeout=120)
        if message["parent_header"].get("msg_id") == request:
            prefix.append(message)
    assert kernel.control("interrupt_request", {}) == {"status": "ok"}
    assert_error(*kernel.collect(request, prefix), "KeyboardInterrupt")
    if os.name == "posix":
        request = kernel.client.execute("input('signal> ')", allow_stdin=True)
        prompt = kernel.client.get_stdin_msg(timeout=120)
        assert prompt["parent_header"]["msg_id"] == request, prompt
        os.killpg(kernel.process.pid, signal.SIGINT)
        assert_error(*kernel.collect(request), "KeyboardInterrupt")
    reply, output = kernel.execute("print(answer)")
    assert reply["status"] == "ok" and text(output) == "42\n", (reply, output)

    # Client control futures need both the reply and parented status messages.
    interrupt = kernel.client.session.msg("interrupt_request", {})
    kernel.client.control_channel.send(interrupt)
    reply, _ = kernel.collect(interrupt["header"]["msg_id"], control=True)
    assert reply == {"status": "ok"}, reply

    subscriber = kernel.client.iopub_channel.socket
    subscriber.setsockopt(zmq.UNSUBSCRIBE, b"")
    for name in ("stdout", "stderr"):
        topic = f"stream.{name}"
        subscriber.setsockopt(zmq.SUBSCRIBE, topic.encode())
        welcome = kernel.client.get_iopub_msg(timeout=30)
        assert welcome["msg_type"] == "iopub_welcome", welcome
        assert welcome["content"] == {"subscription": topic}, welcome
        request = kernel.client.execute(f"written = sys.{name}.write('filtered')")
        message = kernel.client.get_iopub_msg(timeout=30)
        assert message["parent_header"]["msg_id"] == request, message
        assert message["content"] == {"name": name, "text": "filtered"}, message
        assert kernel.reply(request)["content"]["status"] == "ok"
        subscriber.setsockopt(zmq.UNSUBSCRIBE, topic.encode())

    kernel.client.stop_channels()
    kernel.client = kernel.connect()
    reply, output = kernel.execute("print(answer)")
    assert reply["status"] == "ok" and text(output) == "42\n", (reply, output)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(120)
        request = kernel.client.execute(
            "answer += 1\n"
            f"with socket.create_connection({listener.getsockname()!r}) as gate:\n"
            "    gate.recv(1)\n"
            "print('reconnected')"
        )
        connection, _ = listener.accept()
        with connection:
            kernel.client.stop_channels()
            assert kernel.process.poll() is None
            kernel.client = kernel.connect(wait_ready=False)
            # JEP 92's welcome establishes the new IOPub subscription before
            # releasing execution. Missed earlier output need not be replayed.
            while True:
                message = kernel.client.get_iopub_msg(timeout=30)
                if message["msg_type"] == "iopub_welcome":
                    break
            connection.sendall(b"x")
        output = kernel.until_idle(request)
        assert text(output) == "reconnected\n", output
        reply, output = kernel.execute("print(answer)")
        assert reply["status"] == "ok" and text(output) == "43\n", (reply, output)
        assert kernel.execute("answer = 42")[0]["status"] == "ok"

    complete = kernel.reply(kernel.client.complete("ans", cursor_pos=3))["content"]
    assert complete["status"] == "ok" and complete["matches"] == [], complete
    inspect = kernel.reply(kernel.client.inspect("answer", cursor_pos=6))["content"]
    assert inspect["status"] == "ok" and inspect["found"] is False, inspect
    is_complete = kernel.reply(kernel.client.is_complete("if True:"))["content"]
    assert is_complete["status"] == "unknown", is_complete

    reply, _ = kernel.execute("pass", user_expressions={"answer": "answer"})
    assert reply["status"] == "ok", reply
    expression = reply["user_expressions"]["answer"]
    assert (
        expression["status"] == "error" and expression["ename"] == "NotImplementedError"
    ), expression

    for stop_on_error in (True, False):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(120)
            failed = kernel.client.execute(
                "import socket\n"
                f"with socket.create_connection({listener.getsockname()!r}) as gate:\n"
                "    gate.recv(1)\n"
                "raise ValueError('queue fixture')",
                stop_on_error=stop_on_error,
            )
            queued = kernel.client.execute("answer = 42")
            connection, _ = listener.accept()
            with connection:
                connection.sendall(b"x")
            assert_error(*kernel.collect(failed), "ValueError")
            replacement = kernel.client.execute("answer")
            if stop_on_error:
                assert kernel.reply(queued)["content"]["status"] == "aborted"
            else:
                assert kernel.collect(queued)[0]["status"] == "ok"
            reply, output = kernel.collect(replacement)
            assert reply["status"] == "ok" and results(output) == ["42"], (
                reply,
                output,
            )


def slow_subscriber_check(kernel: Kernel) -> None:
    # Read shell replies while IOPub stays connected but undrained. Each
    # cell fits the native output budget even if none of its writes drain.
    # fmt: python
    source = code("""
        import sys

        for i in range(16_000):
            written = sys.stdout.write("x")
        """)
    for _ in range(8):
        request = kernel.client.execute(source)
        reply = kernel.reply(request)["content"]
        if reply["status"] == "error":
            break
    assert reply.get("ename") == "OutputLimitExceeded" and "IOPub" in reply["evalue"], (
        reply
    )
    assert kernel.control("interrupt_request", {}) == {"status": "ok"}
    output = kernel.until_idle(request)
    assert_error(reply, output, "OutputLimitExceeded")
    reply, output = kernel.execute("written")
    assert reply["status"] == "ok" and results(output) == ["1"], (reply, output)


def interrupted_prompt_check(kernel: Kernel) -> None:
    with socket.socket() as gate:
        gate.bind(("127.0.0.1", 0))
        gate.listen()
        gate.settimeout(30)
        request = kernel.client.execute(
            # fmt: python
            code(f"""
                import os
                import socket

                try:
                    answer = input(str(os.getpid()))
                except KeyboardInterrupt:
                    socket.create_connection({gate.getsockname()!r}).close()
                    answer = input("retry> ")
                answer
                """),
            allow_stdin=True,
        )
        first = kernel.client.get_stdin_msg(timeout=30)
        assert first["parent_header"]["msg_id"] == request, first
        worker = int(first["content"]["prompt"])
        adapter = psutil.Process(kernel.process.pid)
        assert worker in {child.pid for child in adapter.children(recursive=True)}
        # Queue a reply while the adapter still knows only the first read.
        adapter.suspend()
        try:
            os.kill(worker, signal.SIGINT)
            gate.accept()[0].close()
            kernel.client.stdin_channel.send(
                kernel.client.session.msg(
                    "input_reply", {"value": "stale"}, parent=first
                )
            )
        finally:
            adapter.resume()
        second = kernel.client.get_stdin_msg(timeout=30)
        assert second["parent_header"]["msg_id"] == request, second
        kernel.client.input("fresh")
        reply, output = kernel.collect(request)
        assert reply["status"] == "ok" and results(output) == ["'fresh'"], (
            reply,
            output,
        )


def cancelled_reply_check(kernel: Kernel) -> None:
    request = kernel.client.execute(
        "import os\ninput(str(os.getpid()))", allow_stdin=True
    )
    prompt = kernel.client.get_stdin_msg(timeout=30)
    assert prompt["parent_header"]["msg_id"] == request, prompt
    worker = psutil.Process(int(prompt["content"]["prompt"]))
    assert worker in psutil.Process(kernel.process.pid).children(recursive=True)
    reply = kernel.client.session.msg("input_reply", {"value": "old"}, parent=prompt)
    marker = reply["header"]["msg_id"].encode()
    home = kernel.root / "console-home"

    def journals() -> list[Path]:
        return list(home.glob("sessions/*/capture/events.jsonl"))

    # The controller must receive the answer before the interrupt, and the
    # worker must see the interrupt before it can consume the answer.
    worker.suspend()
    try:
        kernel.client.stdin_channel.send(reply)
        wait_for_checkpoint(
            lambda: next((p for p in journals() if marker in p.read_bytes()), None),
            "input reply recorded",
            root=home,
            recursive=True,
            watch_files=journals,
        )
        assert kernel.control("interrupt_request", {}) == {"status": "ok"}
    finally:
        worker.resume()
    assert_error(*kernel.collect(request), "KeyboardInterrupt")
    request = kernel.client.execute("input('next> ')", allow_stdin=True)
    assert kernel.client.get_stdin_msg(timeout=30)["parent_header"]["msg_id"] == request
    kernel.client.input("fresh")
    response, output = kernel.collect(request)
    assert response["status"] == "ok" and results(output) == ["'fresh'"], (
        response,
        output,
    )


def worker_exit_checks(kernel: Kernel) -> None:
    # fmt: python
    source = code("""
        import os

        print("before exit", flush=True)
        input("name> ")
        os._exit(17)
        """)
    for silent in (True, False):
        request = kernel.client.execute(source, silent=silent, allow_stdin=True)
        assert (
            kernel.client.get_stdin_msg(timeout=30)["parent_header"]["msg_id"]
            == request
        )
        kernel.client.input("Alice")
        reply, output = kernel.collect(request)
        assert reply["status"] == "error" and reply["ename"] == "ConsoleError", reply
        assert "worker exited with status 17" in reply["evalue"], reply
        diagnostic = reply["evalue"] + "".join(reply["traceback"])
        assert "before exit" not in diagnostic and "name> " not in diagnostic, reply
        assert text(output) == ("" if silent else "before exit\n"), output


def r_shutdown_check(kernel: Kernel) -> None:
    request = kernel.client.execute(
        "reg.finalizer(.GlobalEnv, function(e) cat('finalizer'), onexit = TRUE)"
    )
    assert kernel.collect(request)[0]["status"] == "ok"
    shutdown = kernel.shutdown(restart=False)
    streams = []
    while True:
        message = kernel.client.get_iopub_msg(timeout=30)
        parent = message["parent_header"].get("msg_id")
        if parent == shutdown and message["msg_type"] == "shutdown_reply":
            break
        if message["msg_type"] == "stream":
            assert parent == request, message
            streams.append(message)
    assert text(streams) == "finalizer", streams


def suspended_read_check(kernel: Kernel) -> None:
    handled = "tryCatch(readline(), error = function(e) cat('handled'))"
    reply, output = kernel.execute(handled, allow_stdin=False)
    assert reply["status"] == "ok" and text(output) == "handled", (reply, output)
    source = "suspendInterrupts(saved <- readline('value> '))"
    assert_error(*kernel.execute(source, allow_stdin=False), "StdinNotImplementedError")
    assert not kernel.client.stdin_channel.msg_ready()
    request = kernel.client.execute(source, allow_stdin=True)
    prompt = kernel.client.get_stdin_msg(timeout=30)
    assert prompt["parent_header"]["msg_id"] == request, prompt
    assert kernel.control("interrupt_request", {}) == {"status": "ok"}
    # R defers the interrupt until after saving the answer.
    kernel.client.input("accepted")
    interrupted, output = kernel.collect(request)
    assert_error(interrupted, output, "Interrupt")
    assert interrupted["traceback"] == ["Interrupt: R evaluation interrupted"], (
        interrupted
    )
    reply, output = kernel.execute("cat(saved)")
    assert reply["status"] == "ok" and text(output) == "accepted", (reply, output)


def replacement_input_check(binary: Path) -> None:
    with tempfile.TemporaryDirectory(
        prefix="console-jupyter-replacement-"
    ) as directory:
        root = Path(directory)
        (root / ".Rprofile").write_text("answer <- readline('profile> ')\n")
        kernel = Kernel(binary, "r", root, {"r": {"packages": [], "vanilla": False}})
        try:
            request = kernel.client.execute("q('no')", allow_stdin=True)
            prompt = kernel.client.get_stdin_msg(timeout=30)
            assert prompt["parent_header"]["msg_id"] == request, prompt
            kernel.client.input("first worker")
            assert_error(*kernel.collect(request), "ConsoleError")
            assert_error(
                *kernel.execute("ran <- TRUE", allow_stdin=False),
                "StdinNotImplementedError",
            )
            assert not kernel.client.stdin_channel.msg_ready()
            reply, output = kernel.execute("cat(exists('ran'))")
            assert reply["status"] == "ok" and text(output) == "FALSE", (reply, output)
            kernel.shutdown(restart=False)
        finally:
            kernel.close()


def startup_input_checks(binary: Path) -> None:
    startup = {
        "startup": {
            "language": "python",
            "code": (
                "import sqlite3\n"
                "input('startup> ')\n"
                "_console.sql_connection(sqlite3.connect(':memory:'))"
            ),
        }
    }
    for action in ("reply", "interrupt", "forbid"):
        with tempfile.TemporaryDirectory(
            prefix="console-jupyter-startup-"
        ) as directory:
            # An interrupt during bootstrap must withhold the entire first cell.
            language, source = (
                ("python", "should_not_run = True")
                if action == "interrupt"
                else ("sql", "SELECT 42")
            )
            kernel = Kernel(binary, language, Path(directory), startup)
            try:
                request = kernel.client.execute(source, allow_stdin=action != "forbid")
                if action != "forbid":
                    prompt = kernel.client.get_stdin_msg(timeout=120)
                    assert prompt["parent_header"]["msg_id"] == request, prompt
                    assert prompt["content"] == {
                        "prompt": "startup> ",
                        "password": False,
                    }, prompt
                    if action == "reply":
                        kernel.client.input("continue")
                    else:
                        assert kernel.control("interrupt_request", {}) == {
                            "status": "ok"
                        }
                reply, output = kernel.collect(request)
                if action == "reply":
                    assert reply["status"] == "ok" and "42" in "".join(
                        results(output)
                    ), (reply, output)
                elif action == "interrupt":
                    assert_error(reply, output, "KeyboardInterrupt")
                    reply, output = kernel.execute("'should_not_run' in globals()")
                    assert reply["status"] == "ok" and results(output) == ["False"], (
                        reply,
                        output,
                    )
                else:
                    assert_error(reply, output, "StdinNotImplementedError")
                    assert not kernel.client.stdin_channel.msg_ready()
                kernel.shutdown(restart=False)
            finally:
                kernel.close()


def transport_exit_check(binary: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="console-jupyter-eof-") as directory:
        root = Path(directory)
        kernel = Kernel(binary, "python", root)
        try:
            # Creating a project directory after launch must not redirect recording.
            project = root / ".agents/console"
            project.mkdir(parents=True)
            reply, output = kernel.execute("import os\nprint(os.getpid())")
            assert reply["status"] == "ok", reply
            worker_pid = int(text(output).strip())
            owned = psutil.Process(kernel.process.pid).children(recursive=True)
            assert any(process.pid == worker_pid for process in owned), owned
            # Terminating the public transport closes its private controller
            # pipes. It must not leave the controller or workload running.
            kernel.client.stop_channels()
            kernel.process.terminate()
            kernel.process.wait(timeout=15)
            _, alive = psutil.wait_procs(owned, timeout=30)
            assert not alive, [(process.pid, process.cmdline()) for process in alive]
            journals = list(
                (root / "console-home").glob("sessions/*/capture/events.jsonl")
            )
            assert not (project / "sessions").exists()
            assert len(journals) == 1, journals
            events = [json.loads(line) for line in journals[0].read_text().splitlines()]
            assert events[-1]["event"] == "recording_ended", events[-3:]
        finally:
            kernel.close()


def missing_transport_dependencies(binary: Path) -> None:
    with tempfile.TemporaryDirectory(
        prefix="console-jupyter-dependencies-"
    ) as directory:
        root = Path(directory)
        environment = root / "python"
        subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", str(environment)],
            check=True,
        )
        python = environment / (
            "Scripts/python.exe" if os.name == "nt" else "bin/python"
        )
        connection = root / "connection.json"
        write_connection_file(str(connection))
        result = subprocess.run(
            [
                str(binary),
                "kernel",
                "--language",
                "python",
                "--jupyter-python",
                str(python),
                "--connection-file",
                str(connection),
                "--no-config",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
            env=os.environ | {"MCP_CONSOLE_HOME": str(root / "console-home")},
        )
        assert result.returncode != 0, result
        assert (
            str(python) in result.stderr and "mcp-console[jupyter]" in result.stderr
        ), result.stderr


def run(binary: Path, languages: list[str]) -> None:
    help_result = subprocess.run(
        [binary, "kernel", "--help"], text=True, capture_output=True, check=False
    )
    assert help_result.returncode == 0, help_result.stderr
    missing_transport_dependencies(binary)
    for arguments in (
        ["--connection-file", "unused.json"],
        ["--connection-file", "unused.json", "--language", "javascript"],
    ):
        rejected = subprocess.run(
            [binary, "kernel", *arguments], capture_output=True, check=False
        )
        assert rejected.returncode != 0, rejected
    with tempfile.TemporaryDirectory(prefix="console-jupyter-language-") as directory:
        root = Path(directory)
        connection = root / "connection.json"
        write_connection_file(str(connection))
        config = root / "console.json"
        config.write_text(json.dumps({"languages": ["r"]}))
        optional = root / "optional.json"
        rejected = subprocess.run(
            [
                binary,
                "--config-file",
                optional,
                "--default-config",
                'languages=["python"]',
                "kernel",
                "--language",
                "python",
                "--connection-file",
                connection,
                "--jupyter-python",
                sys.executable,
                "--optional-config-file",
                optional,
                "--config-file",
                config,
            ],
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
            env=os.environ | {"MCP_CONSOLE_HOME": directory},
        )
        assert rejected.returncode != 0, rejected
        assert (
            "kernel language python is disabled by configuration" in rejected.stderr
        ), rejected
    for language in languages:
        with tempfile.TemporaryDirectory(prefix="console-jupyter-") as directory:
            root = Path(directory)
            kernel = Kernel(binary, language, root)
            try:
                info = kernel.reply(kernel.client.kernel_info())["content"]
                assert info["implementation"] == "mcp-console", info
                assert info["language_info"]["name"].lower() == language, info
                assert info["debugger"] is False, info
                if language == "python":
                    python_checks(kernel)
                else:
                    create, read, fail = (
                        (
                            "answer <- 42",
                            "cat(answer, '\\n', sep = '')",
                            "stop('fixture')",
                        )
                        if language == "r"
                        else (
                            "CREATE TABLE answer AS SELECT 42 AS value",
                            "SELECT value FROM answer",
                            "SELECT * FROM absent_fixture_table",
                        )
                    )
                    assert kernel.execute(create)[0]["status"] == "ok"
                    reply, output = kernel.execute(read)
                    visible = (
                        "".join(results(output)) if language == "sql" else text(output)
                    )
                    assert reply["status"] == "ok" and "42" in visible, (
                        reply,
                        output,
                    )
                    assert_error(*kernel.execute(fail))
                    if language == "r":
                        suspended_read_check(kernel)
                if os.name == "posix":
                    # KernelManager's default signal mode interrupts the
                    # process group before requesting an orderly shutdown.
                    os.killpg(kernel.process.pid, signal.SIGINT)
                shutdown = kernel.shutdown(restart=True)
                broadcasts = [
                    m["content"]
                    for m in kernel.until_idle(shutdown)
                    if m["msg_type"] == "shutdown_reply"
                ]
                assert broadcasts == [{"status": "ok", "restart": True}], broadcasts
                if language == "python":
                    journals = list(
                        (root / "console-home").glob("sessions/*/capture/events.jsonl")
                    )
                    recorded_input = [
                        event["message"]["data"]
                        for journal in journals
                        for line in journal.read_text().splitlines()
                        if (event := json.loads(line)).get("message", {}).get("op")
                        == "input"
                    ]
                    assert recorded_input == ["café\n", "\n", "\x04\n"], recorded_input
            finally:
                kernel.close()
            replacement = Kernel(binary, language, root)
            try:
                missing = {
                    "python": "print(answer)",
                    "r": "answer",
                    "sql": "SELECT * FROM answer",
                }[language]
                assert_error(*replacement.execute(missing))
                pending = None
                if language == "python":
                    slow_subscriber_check(replacement)
                    if os.name == "posix":
                        interrupted_prompt_check(replacement)
                        cancelled_reply_check(replacement)
                    worker_exit_checks(replacement)
                    pending = replacement.client.execute(
                        "input('shutdown> ')", allow_stdin=True
                    )
                    prompt = replacement.client.get_stdin_msg(timeout=120)
                    assert prompt["parent_header"]["msg_id"] == pending, prompt
                if language == "r":
                    r_shutdown_check(replacement)
                else:
                    replacement.shutdown(restart=False)
                if pending is not None:
                    assert_error(*replacement.collect(pending))
            finally:
                replacement.close()
            print(
                json.dumps(
                    {
                        "language": language,
                        "status": "passed",
                        "protocol_version": info["protocol_version"],
                        "implementation_version": info["implementation_version"],
                        "jupyter_client": jupyter_client.__version__,
                    }
                )
            )
    if "python" in languages:
        transport_exit_check(binary)
        print(json.dumps({"transport_exit": "passed"}))
    if "r" in languages:
        replacement_input_check(binary)
    if "sql" in languages:
        startup_input_checks(binary)
        print(json.dumps({"startup_input": "passed"}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--language", action="append", choices=("python", "r", "sql"))
    options = parser.parse_args()
    run(options.binary.resolve(), options.language or ["python", "r", "sql"])
