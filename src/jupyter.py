"""Jupyter transport for a process-owned native Console controller.

The shim never evaluates source. The native controller owns preparation,
execution, interruption, worker retirement, and recording settlement.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import threading
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import zmq
    import zmq.asyncio
    from jupyter_client import protocol_version
    from jupyter_client.session import Session
except ImportError as error:
    raise SystemExit(
        f"Jupyter transport dependencies are unavailable in {sys.executable}: {error}. "
        "Install 'mcp-console[jupyter]' in that Python environment and select it "
        "with --jupyter-python."
    ) from error


IOPUB_LIMIT = "Jupyter IOPub queue is full. Further live output was omitted."


@dataclass
class Execution:
    identities: list[bytes]
    request: dict[str, Any]
    count: int
    error: dict[str, Any] | None = None
    prompt: tuple[str, int] | None = None
    iopub_limited: bool = False

    @property
    def id(self) -> str:
        return self.request["header"]["msg_id"]

    @property
    def silent(self) -> bool:
        return self.request["content"].get("silent", False)


class Kernel:
    def __init__(self, options: argparse.Namespace) -> None:
        self.options = options
        connection = json.loads(Path(options.connection_file).read_text())
        if connection["transport"] != "tcp":
            raise ValueError("kernel requires a TCP Jupyter connection file")
        self.session = Session(
            key=connection["key"].encode(),
            signature_scheme=connection["signature_scheme"],
            username="kernel",
        )
        self.context = zmq.asyncio.Context()
        self.sockets = {}
        self.poller = zmq.asyncio.Poller()
        for channel, kind in (
            ("shell", zmq.ROUTER),
            ("control", zmq.ROUTER),
            ("stdin", zmq.ROUTER),
            ("iopub", zmq.XPUB),
            ("hb", zmq.REP),
        ):
            socket = self.context.socket(kind)
            if channel == "iopub":
                socket.setsockopt(zmq.XPUB_VERBOSE, 1)
                socket.setsockopt(zmq.SNDHWM, 100_000)
                socket.setsockopt(zmq.XPUB_NODROP, 1)
            socket.bind(f"tcp://{connection['ip']}:{connection[channel + '_port']}")
            self.sockets[channel] = socket
            self.poller.register(socket, zmq.POLLIN)
        self.queue: deque[tuple[list[bytes], dict[str, Any]]] = deque()
        self.publications: deque[list[bytes]] = deque()
        self.retry_at = 0.0
        self.controls: dict[str, tuple[list[bytes], dict[str, Any]]] = {}
        self.completed_interrupts: list[dict[str, Any]] = []
        self.input_commands: set[str] = set()
        self.active: Execution | None = None
        self.previous: Execution | None = None
        self.shutdown: tuple[list[bytes], dict[str, Any]] | None = None
        self.shutdown_reply: dict[str, Any] | None = None
        self.ready: dict[str, Any] | None = None
        self.count = 0
        self.history: list[list[Any]] = []
        self.stop = asyncio.Event()

    async def send(
        self,
        channel: str,
        kind: str,
        content: dict[str, Any],
        parent: dict[str, Any] | None = None,
        identities: list[bytes] | None = None,
    ) -> dict[str, Any]:
        message = self.session.msg(kind, content, parent=parent)
        if channel == "iopub" and identities is None:
            topic = f"stream.{content['name']}" if kind == "stream" else kind
            identities = [topic.encode()]
        frames = self.session.serialize(message, ident=identities)
        if channel == "iopub":
            self.publications.append(frames)
            if len(self.publications) == 1:
                await self.publish()
        else:
            await self.sockets[channel].send_multipart(frames)
        return message

    async def publish(self) -> None:
        # Keep the first blocked publication and the protocol messages that
        # follow it in order. No more live data or new cells until they drain.
        while self.publications:
            try:
                await self.sockets["iopub"].send_multipart(
                    self.publications[0], flags=zmq.DONTWAIT
                )
            except zmq.Again:
                # XPUB can report POLLOUT while a matched subscriber is full.
                # Retry on a timer without blocking control, stdin or heartbeat.
                self.retry_at = asyncio.get_running_loop().time() + 0.05
                return
            self.publications.popleft()

    async def receive(
        self, channel: str, flags: int = 0
    ) -> tuple[list[bytes], dict[str, Any]] | None:
        try:
            frames = await self.sockets[channel].recv_multipart(flags=flags)
        except zmq.Again:
            # A stop_on_error drain can consume a ready shell message before
            # the outstanding poll returns.
            return None
        try:
            identities, message = self.session.feed_identities(frames)
            return identities, self.session.deserialize(message)
        except ValueError as error:
            print(f"kernel {channel}: {error}", file=sys.stderr)
            return None

    async def status(self, request: dict[str, Any], state: str) -> None:
        await self.send("iopub", "status", {"execution_state": state}, request)

    def write_command(self, command: dict[str, Any]) -> None:
        assert self.backend.stdin is not None
        self.backend.stdin.write(
            (json.dumps(command, ensure_ascii=False) + "\n").encode()
        )

    async def command(self, command: dict[str, Any]) -> None:
        self.write_command(command)
        await self.backend.stdin.drain()

    def signal_interrupt(self) -> None:
        # Run on the event loop. Queue this interrupt before a subsequent
        # execute command, without inventing a Jupyter request to answer.
        if self.active is not None and self.shutdown is None:
            self.write_command({"op": "interrupt"})

    async def read_backend(self) -> AsyncIterator[dict[str, Any]]:
        assert self.backend.stdout is not None
        pending = bytearray()
        while chunk := await self.backend.stdout.read(65536):
            pending.extend(chunk)
            while (end := pending.find(b"\n")) >= 0:
                line = bytes(pending[:end])
                del pending[: end + 1]
                yield json.loads(line)
        if pending:
            raise ValueError(
                "kernel controller closed with an incomplete JSONL message"
            )
        yield {"event": "exited", "returncode": await self.backend.wait()}

    async def control(self, identities: list[bytes], request: dict[str, Any]) -> None:
        kind = request["header"]["msg_type"]
        if self.shutdown is not None:
            return
        if kind not in {"interrupt_request", "shutdown_request"}:
            return
        await self.status(request, "busy")
        request_id = request["header"]["msg_id"]
        if kind == "shutdown_request":
            self.shutdown = identities, request
            self.poller.unregister(self.sockets["shell"])
        # An interrupt acknowledges delivery. R may defer it until input ends.
        self.controls[request_id] = identities, request
        await self.command({"id": request_id, "op": kind.removesuffix("_request")})

    async def stdin(self, identities: list[bytes], request: dict[str, Any]) -> None:
        execution = self.active
        if (
            request["header"]["msg_type"] != "input_reply"
            or self.shutdown is not None
            or execution is None
            or execution.prompt is None
        ):
            return
        input_id, prompt_id = execution.prompt
        parent = request["parent_header"].get("msg_id")
        # jupyter_client sends parentless replies; a supplied parent must match.
        if identities != execution.identities or (
            parent is not None and parent != input_id
        ):
            return
        execution.prompt = None
        request_id = request["header"]["msg_id"]
        self.input_commands.add(request_id)
        await self.command(
            {
                "id": request_id,
                "op": "input",
                "execution_id": execution.id,
                "prompt_id": prompt_id,
                # Terminate this answer for the worker's line readers.
                "data": request["content"]["value"] + "\n",
            }
        )

    async def backend_event(self, event: dict[str, Any]) -> None:
        kind = event["event"]
        if kind == "ready":
            assert self.ready is None and event["language"] == self.options.language
            self.ready = event
            return
        if kind == "exited":
            if self.shutdown_reply is None or self.shutdown is None:
                raise RuntimeError(
                    f"kernel controller exited unexpectedly ({event['returncode']})"
                )
            identities, request = self.shutdown
            if not self.shutdown_reply["ok"]:
                reply = self.error("ConsoleError", self.shutdown_reply["error"])
            elif event["returncode"] != 0:
                reply = self.error(
                    "ConsoleError",
                    f"kernel controller exited with status {event['returncode']}",
                )
            else:
                reply = {"status": "ok"}
            reply["restart"] = request["content"]["restart"]
            await self.send("control", "shutdown_reply", reply, request, identities)
            # Other frontends can be waiting for input from this kernel.
            await self.send("iopub", "shutdown_reply", reply, request)
            await self.status(request, "idle")
            self.stop.set()
            return
        if kind == "reply":
            if event["id"] in self.input_commands:
                self.input_commands.remove(event["id"])
                if not event["ok"]:
                    print(f"kernel input: {event['error']}", file=sys.stderr)
                return
            identities, request = self.controls.pop(event["id"])
            if request["header"]["msg_type"] == "shutdown_request":
                self.shutdown_reply = event
            else:
                reply = (
                    {"status": "ok"}
                    if event["ok"]
                    else self.error("ConsoleError", event["error"])
                )
                await self.send(
                    "control", "interrupt_reply", reply, request, identities
                )
                self.completed_interrupts.append(request)
            return
        execution = (
            self.active
            if self.active and self.active.id == event["id"]
            else self.previous
        )
        assert execution is not None and execution.id == event["id"], (
            "unknown execution event"
        )
        if kind == "input_ended":
            execution.prompt = None
        elif kind == "input":
            assert execution.request["content"].get("allow_stdin", True)
            if self.shutdown is None:
                assert execution.prompt is None, "managed input is already outstanding"
                message = await self.send(
                    "stdin",
                    "input_request",
                    {"prompt": event["prompt"], "password": False},
                    execution.request,
                    execution.identities,
                )
                execution.prompt = (message["header"]["msg_id"], event["prompt_id"])
        elif kind == "complete":
            assert execution is self.active
            assert event["status"] == ("error" if execution.error else "ok")
            if execution.iopub_limited:
                execution.error = self.diagnostic("OutputLimitExceeded", IOPUB_LIMIT)
            abort = execution.error is not None and execution.request["content"].get(
                "stop_on_error", True
            )
            if abort:
                # Freeze the queue before any visible failure. A frontend may
                # submit its replacement as soon as it sees the IOPub error.
                while self.sockets["shell"].getsockopt(zmq.EVENTS) & zmq.POLLIN:
                    if request := await self.receive("shell", flags=zmq.DONTWAIT):
                        self.queue.append(request)
            if execution.error is not None:
                if not execution.silent:
                    await self.send(
                        "iopub", "error", execution.error, execution.request
                    )
                reply = {"status": "error", **execution.error}
            else:
                reply = {
                    "status": "ok",
                    "user_expressions": {
                        key: self.error(
                            "NotImplementedError", "user_expressions are not supported"
                        )
                        for key in execution.request["content"].get(
                            "user_expressions", {}
                        )
                    },
                }
            reply["execution_count"] = execution.count
            await self.send(
                "shell", "execute_reply", reply, execution.request, execution.identities
            )
            await self.status(execution.request, "idle")
            self.active, self.previous = None, execution
            if abort:
                await self.abort_queued()
        elif kind == "error":
            assert execution.error is None
            execution.error = {
                key: event[key] for key in ("ename", "evalue", "traceback")
            }
        elif not execution.silent and not execution.iopub_limited:
            if self.publications:
                execution.iopub_limited = True
                if execution is self.active:
                    self.signal_interrupt()
                else:
                    await self.send(
                        "iopub",
                        "stream",
                        {"name": "stderr", "text": IOPUB_LIMIT + "\n"},
                        execution.request,
                    )
                return
            if kind == "stream":
                content = {"name": event["name"], "text": event["text"]}
                message_type = "stream"
            elif kind == "display":
                content = {"data": {event["mime_type"]: event["data"]}, "metadata": {}}
                message_type = "display_data"
            elif kind == "result":
                content = {
                    "data": {"text/plain": event["text"].removesuffix("\n")},
                    "metadata": {},
                    "execution_count": execution.count,
                }
                message_type = "execute_result"
            else:
                raise ValueError(f"unknown controller event: {kind}")
            await self.send("iopub", message_type, content, execution.request)

    async def abort_queued(self) -> None:
        retained = deque()
        while self.queue:
            identities, request = self.queue.popleft()
            if request["header"]["msg_type"] != "execute_request":
                retained.append((identities, request))
                continue
            await self.status(request, "busy")
            await self.send(
                "shell",
                "execute_reply",
                {"status": "aborted", "execution_count": self.count},
                request,
                identities,
            )
            await self.status(request, "idle")
        self.queue = retained

    @staticmethod
    def diagnostic(name: str, value: str) -> dict[str, Any]:
        return {
            "ename": name,
            "evalue": value,
            "traceback": [f"{name}: {value}"],
        }

    def error(self, name: str, value: str) -> dict[str, Any]:
        return {"status": "error", **self.diagnostic(name, value)}

    def history_reply(self, content: dict[str, Any]) -> dict[str, Any]:
        kind = content["hist_access_type"]
        if content.get("output", False) or kind not in {"tail", "range"}:
            return self.error(
                "NotImplementedError",
                "history supports source-only tail and range requests for this kernel process",
            )
        if kind == "tail":
            count = max(0, content.get("n", 0))
            entries = self.history[-count:] if count else []
        elif content.get("session", 0) not in {0, 1}:
            entries = []
        else:
            start = content.get("start") or 0
            stop = content.get("stop")
            entries = [
                entry
                for entry in self.history
                if start <= entry[1] and (stop is None or entry[1] < stop)
            ]
        return {"status": "ok", "history": entries}

    async def next_request(self) -> None:
        # Clients wait for the interrupt's own idle, but Kallichore advances
        # its queue on any idle. An acknowledgment can precede a deferred
        # interrupt, so wait for the cell to finish before publishing idle.
        if self.active is None:
            for request in self.completed_interrupts:
                await self.status(request, "idle")
            self.completed_interrupts.clear()
        while (
            self.queue
            and not self.publications
            and not self.controls
            and self.active is None
            and self.shutdown is None
            and self.ready is not None
        ):
            identities, request = self.queue.popleft()
            kind = request["header"]["msg_type"]
            content = request["content"]
            if kind not in {
                "execute_request",
                "kernel_info_request",
                "complete_request",
                "inspect_request",
                "is_complete_request",
                "history_request",
                "comm_info_request",
            }:
                continue
            await self.status(request, "busy")
            if kind == "execute_request":
                if content.get("store_history", True) and not content.get(
                    "silent", False
                ):
                    self.count += 1
                    self.history.append([1, self.count, content["code"]])
                self.active = Execution(identities, request, self.count)
                if not self.active.silent:
                    await self.send(
                        "iopub",
                        "execute_input",
                        {"code": content["code"], "execution_count": self.count},
                        request,
                    )
                await self.command(
                    {
                        "id": self.active.id,
                        "op": "execute",
                        "code": content["code"],
                        "allow_stdin": content.get("allow_stdin", True),
                        "silent": self.active.silent,
                    }
                )
                return
            if kind == "kernel_info_request":
                mime, suffix = {
                    "r": ("text/x-r-source", ".r"),
                    "python": ("text/x-python", ".py"),
                    "sql": ("text/x-sql", ".sql"),
                }[self.options.language]
                reply = {
                    "status": "ok",
                    "protocol_version": protocol_version,
                    "implementation": "mcp-console",
                    "implementation_version": self.ready["implementation_version"],
                    "language_info": {
                        "name": self.options.language,
                        "version": "",
                        "mimetype": mime,
                        "file_extension": suffix,
                    },
                    "banner": f"MCP Console — {self.options.language}",
                    "help_links": [],
                    "debugger": False,
                    "supported_features": ["iopub_welcome"],
                }
            elif kind == "complete_request":
                reply = {
                    "status": "ok",
                    "matches": [],
                    "cursor_start": content["cursor_pos"],
                    "cursor_end": content["cursor_pos"],
                    "metadata": {},
                }
            elif kind == "inspect_request":
                reply = {"status": "ok", "found": False, "data": {}, "metadata": {}}
            elif kind == "is_complete_request":
                reply = {"status": "unknown", "indent": ""}
            elif kind == "history_request":
                reply = self.history_reply(content)
            else:
                reply = {"status": "ok", "comms": {}}
            await self.send(
                "shell",
                kind.removesuffix("request") + "reply",
                reply,
                request,
                identities,
            )
            await self.status(request, "idle")

    async def run(self) -> int:
        arguments = self.options.arguments
        if arguments[:1] == ["--"]:
            arguments = arguments[1:]
        # All Jupyter sockets are bound before the controller can prepare runtimes.
        self.backend = await asyncio.create_subprocess_exec(
            self.options.binary,
            "kernel-controller",
            "--language",
            self.options.language,
            *arguments,
            # Unix managers signal the whole kernel process group, even
            # before shutdown. The controller owns worker interruption.
            start_new_session=os.name == "posix",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        # Keep one read in flight. A slow adapter must back up the native
        # pipe rather than accumulate an independent queue of payloads.
        events = self.read_backend()
        reader = asyncio.create_task(anext(events))
        polling = asyncio.ensure_future(self.poller.poll())
        stopped = asyncio.create_task(self.stop.wait())
        loop = asyncio.get_running_loop()
        previous_signal = signal.signal(
            signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(self.stop.set)
        )
        if sys.platform == "win32":
            # Only the Windows launcher stays alive. Its private pipe closes
            # even when a kernel manager terminates it without a shutdown.
            def watch_launcher() -> None:
                os.read(sys.stdin.fileno(), 1)
                loop.call_soon_threadsafe(self.stop.set)

            threading.Thread(target=watch_launcher, daemon=True).start()
        else:
            loop.add_signal_handler(signal.SIGINT, self.signal_interrupt)
        try:
            while not self.stop.is_set():
                done, _ = await asyncio.wait(
                    (polling, reader, stopped),
                    return_when=asyncio.FIRST_COMPLETED,
                    timeout=max(0, self.retry_at - loop.time())
                    if self.publications
                    else None,
                )
                if stopped in done:
                    break
                if self.publications and loop.time() >= self.retry_at:
                    await self.publish()
                ready = dict(polling.result()) if polling in done else {}
                if self.sockets["hb"] in ready:
                    await self.sockets["hb"].send_multipart(
                        await self.sockets["hb"].recv_multipart()
                    )
                if self.sockets["iopub"] in ready:
                    subscription = await self.sockets["iopub"].recv()
                    if subscription[:1] == b"\x01":
                        # A filtered subscriber can only see its own topic.
                        topic = subscription[1:]
                        await self.send(
                            "iopub",
                            "iopub_welcome",
                            {"subscription": topic.decode(errors="replace")},
                            identities=[topic],
                        )
                if self.sockets["control"] in ready and (
                    request := await self.receive("control")
                ):
                    await self.control(*request)
                if (
                    self.sockets["shell"] in ready
                    and self.shutdown is None
                    and (request := await self.receive("shell", flags=zmq.DONTWAIT))
                ):
                    self.queue.append(request)
                if self.sockets["stdin"] in ready and (
                    request := await self.receive("stdin")
                ):
                    await self.stdin(*request)
                if reader in done:
                    await self.backend_event(reader.result())
                    if self.stop.is_set():
                        break
                    reader = asyncio.create_task(anext(events))
                if polling in done:
                    polling = asyncio.ensure_future(self.poller.poll())
                await self.next_request()
        finally:
            signal.signal(signal.SIGTERM, previous_signal)
            if os.name == "posix":
                loop.remove_signal_handler(signal.SIGINT)
            self.backend.stdin.close()
            # EOF asks the native owner to retire its processes and recordings.
            # Continue draining stdout while it does so, including on SIGTERM.
            reader.cancel()
            polling.cancel()
            stopped.cancel()
            await asyncio.gather(reader, polling, stopped, return_exceptions=True)
            await events.aclose()
            while await self.backend.stdout.read(65536):
                pass
            returncode = await self.backend.wait()
            # Pending IOPub frames and socket linger share the same shutdown
            # budget. A stalled subscriber cannot prevent process retirement.
            deadline = loop.time() + 1
            while self.publications and loop.time() < deadline:
                await asyncio.sleep(max(0, self.retry_at - loop.time()))
                await self.publish()
            linger = max(0, int((deadline - loop.time()) * 1000))
            for socket in self.sockets.values():
                socket.close(linger=linger)
            self.context.term()
        return returncode


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection-file", required=True)
    parser.add_argument("--language", required=True, choices=("r", "python", "sql"))
    parser.add_argument("--binary", required=True)
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    raise SystemExit(asyncio.run(Kernel(parser.parse_args()).run()))


if __name__ == "__main__":
    main()
