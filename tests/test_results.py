from __future__ import annotations

import http.client
import json
import socket
import time
import unittest

from linux.runner.results import ResultReceiver


class ResultReceiverTest(unittest.TestCase):
    def setUp(self):
        self.receiver = ResultReceiver("127.0.0.1", 0, "run-1", "token-1")
        self.receiver.start()
        self.addCleanup(self.receiver.close)
        self.port = self.receiver.port

    def request(self, body, token="token-1", path="/noop/result", method="POST"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        if isinstance(body, dict):
            raw = json.dumps(body).encode()
        else:
            raw = body
        conn.request(method, path, body=raw, headers={"Authorization": "Bearer " + token, "Content-Length": str(len(raw))})
        response = conn.getresponse()
        response.read()
        status = response.status
        conn.close()
        return status

    def valid(self, run_id="run-1"):
        return {"run_id": run_id, "type": "noop", "result": "ready"}

    def test_exact_valid_result(self):
        self.assertEqual(self.request(self.valid()), 204)
        self.assertEqual(self.receiver._result, self.valid())

    def raw_request(self, request_bytes):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.sendall(request_bytes)
            response = sock.recv(4096)
        return int(response.split(b" ", 2)[1])

    def test_duplicate_headers_and_transfer_encoding_rejected(self):
        body = json.dumps(self.valid()).encode()
        duplicate = (
            b"POST /noop/result HTTP/1.1\r\nHost: x\r\n"
            + b"Authorization: Bearer token-1\r\nAuthorization: Bearer token-1\r\n"
            + b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )
        self.assertEqual(self.raw_request(duplicate), 400)
        chunked = (
            b"POST /noop/result HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer token-1\r\n"
            + b"Transfer-Encoding: chunked\r\nContent-Length: 1\r\n\r\n0\r\n\r\n"
        )
        self.assertEqual(self.raw_request(chunked), 400)

    def test_close_interrupts_partial_request_before_socket_timeout(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        try:
            request = (
                b"POST /noop/result HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer token-1\r\n"
                b"Content-Length: 100\r\n\r\n{}"
            )
            sock.sendall(request)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and self.receiver._server.active_socket is None:
                time.sleep(0.01)
            self.assertIsNotNone(self.receiver._server.active_socket)
            started = time.monotonic()
            self.receiver.close()
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2)
            self.assertFalse(self.receiver._thread.is_alive())
        finally:
            sock.close()

    def test_wrong_token_and_run_rejected(self):
        self.assertEqual(self.request(self.valid(), token="wrong"), 403)
        self.assertEqual(self.request(self.valid(), token="token-é"), 403)
        self.assertEqual(self.request(self.valid("wrong-run")), 403)
        self.assertIsNone(self.receiver._result)

    def test_other_paths_methods_malformed_and_oversized_rejected(self):
        self.assertEqual(self.request(self.valid(), path="/other"), 404)
        self.assertEqual(self.request(b"", method="GET"), 404)
        self.assertEqual(self.request(b"{"), 400)
        self.assertEqual(self.request(b"x" * 513), 413)

    def test_extra_or_wrong_fields_rejected(self):
        value = self.valid()
        value["extra"] = True
        self.assertEqual(self.request(value), 403)
        self.assertEqual(self.request({"run_id": "run-1", "type": "noop", "result": "other"}), 403)

    def test_replay_rejected(self):
        self.assertEqual(self.request(self.valid()), 204)
        self.assertEqual(self.request(self.valid()), 409)


if __name__ == "__main__":
    unittest.main()
