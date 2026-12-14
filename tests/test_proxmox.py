from __future__ import annotations

import json
import tempfile
import unittest
import urllib.parse
import urllib.request
from pathlib import Path

from linux.runner.proxmox import Proxmox, ProxmoxAuthenticationError, ProxmoxValidationError


class FakeResponse:
    def __init__(self, data, status=200):
        self.data = data
        self.status = status
    def read(self, limit=-1):
        return json.dumps({"data": self.data}).encode()
    def getcode(self):
        return self.status
    def __enter__(self):
        return self
    def __exit__(self, exc_type, exc, tb):
        return None


class ProxmoxMappingTest(unittest.TestCase):
    def make_client(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        token_file = Path(tmp.name) / "token"
        token_file.write_text("test-token-not-a-secret", encoding="utf-8")
        calls = []
        def transport(request, timeout, context):
            body = request.data.decode() if request.data else ""
            calls.append((request.get_method(), request.full_url, body, dict(request.header_items())))
            path = urllib.parse.urlsplit(request.full_url).path
            if path.endswith("/status/current"):
                return FakeResponse({"status": "stopped", "vmid": 1000})
            if path.endswith("/snapshot"):
                return FakeResponse([{"name": "baseline"}, {"name": "current", "parent": "baseline"}])
            if "/tasks/" in path:
                return FakeResponse({"status": "stopped", "exitstatus": "OK"})
            if path.endswith("/agent/ping"):
                return FakeResponse(None)
            return FakeResponse("UPID:node:00000001")
        client = Proxmox(
            "https://192.168.10.253:8006",
            "pve",
            str(token_file),
            timeout=3,
            transport=transport,
        )
        return client, calls

    def test_status_and_snapshot_mapping(self):
        client, calls = self.make_client()
        self.assertEqual(client.status(), "stopped")
        self.assertEqual(client.baseline_parent(), "baseline")
        self.assertEqual(calls[0][1], "https://192.168.10.253:8006/api2/json/nodes/pve/qemu/1000/status/current")
        self.assertEqual(calls[1][1], "https://192.168.10.253:8006/api2/json/nodes/pve/qemu/1000/snapshot")
        self.assertEqual(calls[0][3]["Authorization"], "PVEAPIToken=test-token-not-a-secret")

    def test_mutations_and_quoted_task_mapping(self):
        client, calls = self.make_client()
        upid = client.submit("rollback", "baseline")
        self.assertTrue(upid.startswith("UPID:"))
        method, url, body, _ = calls[-1]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/api2/json/nodes/pve/qemu/1000/snapshot/baseline/rollback"))
        self.assertEqual(urllib.parse.parse_qs(body), {"start": ["0"]})
        self.assertEqual(client.task_status("UPID:node:00000001"), "OK")
        task_url = calls[-1][1]
        self.assertIn("/tasks/UPID%3Anode%3A00000001/status", task_url)
        self.assertNotIn("UPID:node", task_url)

    def test_power_operations_are_fixed(self):
        client, calls = self.make_client()
        client.submit("start", "baseline")
        self.assertTrue(calls[-1][1].endswith("/qemu/1000/status/start"))
        client.submit("shutdown", "baseline")
        self.assertTrue(calls[-1][1].endswith("/qemu/1000/status/shutdown"))
        client.submit("stop", "baseline")
        self.assertTrue(calls[-1][1].endswith("/qemu/1000/status/stop"))
        with self.assertRaises(ValueError):
            client.submit("exec", "baseline")

    def test_file_write_exact_fixed_fields(self):
        client, calls = self.make_client()
        manifest = {"type": "noop", "run_id": "r", "token": "t"}
        client.write_manifest(manifest)
        method, url, body, _ = calls[-1]
        fields = urllib.parse.parse_qs(body)
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/qemu/1000/agent/file-write"))
        self.assertEqual(fields["file"], [r"C:\ProgramData\KSARunner\user-inbox\manifest.json"])
        self.assertEqual(fields["content"], [json.dumps(manifest, separators=(",", ":"), sort_keys=True)])
        self.assertEqual(fields["encode"], ["1"])


    def test_agent_ping_retryable_except_auth(self):
        client, _ = self.make_client()
        def unavailable(request, timeout, context):
            error = urllib.error.HTTPError(request.full_url, 500, "agent unavailable", {}, None)
            error.close()
            raise error
        client._transport = unavailable
        self.assertFalse(client.agent_ready())
        def denied(request, timeout, context):
            error = urllib.error.HTTPError(request.full_url, 401, "denied", {}, None)
            error.close()
            raise error
        client._transport = denied
        with self.assertRaises(ProxmoxAuthenticationError):
            client.agent_ready()

    def test_strict_status_validation_and_auth_classification(self):
        client, _ = self.make_client()
        def bad_transport(request, timeout, context):
            return FakeResponse({"status": "mystery"})
        client._transport = bad_transport
        with self.assertRaises(ProxmoxValidationError):
            client.status()
        def auth_transport(request, timeout, context):
            error = urllib.error.HTTPError(request.full_url, 403, "forbidden", {}, None)
            error.close()
            raise error
        client._transport = auth_transport
        with self.assertRaises(ProxmoxAuthenticationError) as cm:
            client.status()
        self.assertNotIn("secret", str(cm.exception))
        self.assertNotIn("body", str(cm.exception).lower())


if __name__ == "__main__":
    unittest.main()
