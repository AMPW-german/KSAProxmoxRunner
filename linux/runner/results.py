"""Single-purpose per-run noop result receiver."""

from __future__ import annotations

import hmac
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

MAX_CONTENT_LENGTH = 512
EXPECTED_OBJECT = {"run_id", "type", "result"}


class ResultReceiver:
    """One-run scoped HTTP receiver with one bounded worker thread."""

    def __init__(self, host: str, port: int, run_id: str, token: str) -> None:
        self.run_id = run_id
        self.token = token
        self._event = threading.Event()
        self._result: dict[str, Any] | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            timeout = 5

            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(5)

            def log_message(self, format: str, *args: Any) -> None:
                return

            def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
                self.close_connection = True
                super().send_error(code, message, explain)

            def _reject(self, status: int) -> None:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

            def do_GET(self) -> None:
                self._reject(404)

            def do_PUT(self) -> None:
                self._reject(404)

            def do_DELETE(self) -> None:
                self._reject(404)

            def do_POST(self) -> None:
                if self.path != "/noop/result":
                    self._reject(404)
                    return
                try:
                    if self.headers.get("Transfer-Encoding") is not None:
                        self._reject(400)
                        return
                    length_values = self.headers.get_all("Content-Length", [])
                    auth_values = self.headers.get_all("Authorization", [])
                    if len(length_values) != 1 or len(auth_values) != 1:
                        self._reject(400)
                        return
                    length_text = length_values[0]
                    if not length_text.isdigit():
                        self._reject(411)
                        return
                    length = int(length_text)
                    if length > MAX_CONTENT_LENGTH:
                        self._reject(413)
                        return
                    body = self.rfile.read(length)
                    if len(body) != length:
                        self._reject(400)
                        return
                    obj = json.loads(body.decode("utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    self._reject(400)
                    return
                auth = auth_values[0]
                expected = "Bearer " + outer.token
                if (
                    not isinstance(obj, dict)
                    or set(obj) != EXPECTED_OBJECT
                    or obj.get("type") != "noop"
                    or obj.get("result") != "ready"
                    or not isinstance(obj.get("run_id"), str)
                    or len(auth) != len(expected)
                    or not hmac.compare_digest(auth.encode("utf-8"), expected.encode("ascii"))
                    or not hmac.compare_digest(obj["run_id"].encode("utf-8"), outer.run_id.encode("ascii"))
                ):
                    self._reject(403)
                    return
                if outer._event.is_set():
                    self._reject(409)
                    return
                outer._result = obj
                outer._event.set()
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

        class Server(HTTPServer):
            def __init__(self, *args, **kwargs):
                self.guard = threading.Lock()
                self.closing = False
                self.active_socket = None
                super().__init__(*args, **kwargs)

            def process_request(self, request, client_address) -> None:
                with self.guard:
                    if self.closing:
                        self.shutdown_request(request)
                        return
                    self.active_socket = request
                try:
                    super().process_request(request, client_address)
                finally:
                    with self.guard:
                        if self.active_socket is request:
                            self.active_socket = None

            def interrupt_requests(self) -> None:
                with self.guard:
                    self.closing = True
                    active = self.active_socket
                if active is not None:
                    try:
                        active.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

            def handle_error(self, request, client_address) -> None:
                return

        self._server = Server((host, port), Handler)
        self._server.timeout = 5
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
        )

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    def start(self) -> None:
        self._thread.start()

    def wait(self, deadline: float, now, sleep) -> dict[str, Any] | None:
        while now() < deadline and not self._event.is_set():
            sleep(min(0.1, max(0.0, deadline - now())))
        return self._result if self._event.is_set() else None

    def close(self) -> None:
        self._server.interrupt_requests()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
