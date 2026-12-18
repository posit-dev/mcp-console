"""Explicit proxy inputs required by the pinned native runner."""

import socket
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NATIVE_PROXY = {
    "enabled": True,
    "enableSocks5": True,
    "enableSocks5Udp": False,
    "allowUpstreamProxy": False,
    "dangerouslyAllowAllUnixSockets": False,
    "mode": "full",
    "allowLocalBinding": False,
}


class _Origin(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "7")
        self.end_headers()
        self.wfile.write(b"allowed")

    do_POST = do_GET

    def log_message(self, *_) -> None:
        pass


@contextmanager
def http_origin_port() -> Iterator[int]:
    with ThreadingHTTPServer(("127.0.0.1", 0), _Origin) as origin:
        thread = threading.Thread(target=origin.serve_forever)
        thread.start()
        try:
            yield origin.server_port
        finally:
            origin.shutdown()
            thread.join()


@contextmanager
def host_tcp_ports() -> Iterator[list[int]]:
    # The Linux sandbox has up to two loopback proxy listeners in its own network
    # namespace. Three host listeners leave a port free of either proxy endpoint.
    with ExitStack() as stack:
        listeners = [stack.enter_context(socket.socket()) for _ in range(3)]
        for listener in listeners:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
        yield [listener.getsockname()[1] for listener in listeners]
