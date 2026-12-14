"""Small, strict Proxmox API client for the single pinned runner VM."""

from __future__ import annotations

import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable


class ProxmoxError(RuntimeError):
    """Proxmox failure safe to report without API response details."""


class ProxmoxAuthenticationError(ProxmoxError):
    """Authentication or authorization failed; retrying will not help."""


class ProxmoxValidationError(ProxmoxError):
    """A safety-critical Proxmox response did not have the expected shape."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _urllib_transport(request, timeout: float, context: ssl.SSLContext):
    opener = urllib.request.build_opener(
        _NoRedirect(),
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=context),
    )
    return opener.open(request, timeout=timeout)


Transport = Callable[[urllib.request.Request, float, ssl.SSLContext], Any]
_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]*\Z")


class Proxmox:
    """Proxmox API access scoped by construction to node/VM 1000.

    The token is read from a systemd credential file. Response bodies are never
    included in raised errors because Proxmox can echo request data in them.
    """

    VMID = 1000
    OPERATIONS = {"rollback", "start", "shutdown", "stop"}

    def __init__(
        self,
        base_url: str,
        node: str,
        token_credential_file: str,
        *,
        ca_file: str | None = None,
        timeout: float = 10.0,
        shutdown_task_timeout: int | None = None,
        transport: Transport | None = None,
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("base_url must be a credential-free HTTPS host URL without a path")
        self.base_url = base_url.rstrip("/")
        self.node = self._validate_name(node, "node")
        self.timeout = timeout
        self.shutdown_task_timeout = shutdown_task_timeout
        token = Path(token_credential_file).read_text(encoding="utf-8").strip()
        if not token or any(c in token for c in "\r\n"):
            raise ValueError("invalid Proxmox token credential")
        self._authorization = "PVEAPIToken=" + token
        self._context = ssl.create_default_context(cafile=ca_file)
        self._transport = transport or _urllib_transport

    @staticmethod
    def _validate_name(value: str, field: str) -> str:
        if not _NAME_RE.fullmatch(value):
            raise ValueError(f"invalid {field}")
        return value

    def _request(self, method: str, path: str, fields: dict[str, str | int] | None = None) -> Any:
        body = None
        if fields is not None:
            body = urllib.parse.urlencode(fields).encode("ascii")
        request = urllib.request.Request(
            self.base_url + path,
            data=body,
            method=method,
            headers={"Authorization": self._authorization},
        )
        try:
            with self._transport(request, self.timeout, self._context) as response:
                status = getattr(response, "status", response.getcode())
                raw = response.read(1024 * 1024)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise ProxmoxAuthenticationError("Proxmox authentication or authorization failed") from None
            if exc.code in (301, 302, 303, 307, 308):
                raise ProxmoxError("Proxmox API attempted a redirect") from None
            raise ProxmoxError(f"Proxmox API returned HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as exc:
            raise ProxmoxError("Proxmox API transport failed") from exc
        if status in (401, 403):
            raise ProxmoxAuthenticationError("Proxmox authentication or authorization failed")
        if status in (301, 302, 303, 307, 308):
            raise ProxmoxError("Proxmox API attempted a redirect")
        if status < 200 or status >= 300:
            raise ProxmoxError(f"Proxmox API returned HTTP {status}")
        try:
            reply = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProxmoxValidationError("Proxmox API returned malformed JSON") from exc
        if not isinstance(reply, dict) or "data" not in reply:
            raise ProxmoxValidationError("Proxmox API reply missing data")
        return reply["data"]

    def _vm_path(self) -> str:
        node = urllib.parse.quote(self.node, safe="")
        return f"/api2/json/nodes/{node}/qemu/{self.VMID}"

    def status(self) -> str:
        data = self._request("GET", self._vm_path() + "/status/current")
        if not isinstance(data, dict) or set(("status",)).difference(data):
            raise ProxmoxValidationError("VM status reply missing status")
        status = data["status"]
        if status not in ("running", "stopped", "paused"):
            raise ProxmoxValidationError("VM status reply had unexpected status")
        return status

    def baseline_parent(self) -> str | None:
        data = self._request("GET", self._vm_path() + "/snapshot")
        if not isinstance(data, list):
            raise ProxmoxValidationError("snapshot reply was not a list")
        current = None
        for row in data:
            if isinstance(row, dict) and row.get("name") == "current":
                current = row
                break
        if current is None:
            raise ProxmoxValidationError("snapshot reply missing current row")
        parent = current.get("parent")
        if parent is not None and not isinstance(parent, str):
            raise ProxmoxValidationError("snapshot current parent was invalid")
        return parent

    def submit(self, operation: str, baseline: str) -> str:
        if operation not in self.OPERATIONS:
            raise ValueError("operation is not allowlisted")
        self._validate_name(baseline, "baseline")
        if baseline == "current":
            raise ValueError("baseline must not be reserved current")
        if operation == "rollback":
            snapshot = urllib.parse.quote(baseline, safe="")
            path = f"{self._vm_path()}/snapshot/{snapshot}/rollback"
            fields: dict[str, str | int] = {"start": 0}
        else:
            path = f"{self._vm_path()}/status/{operation}"
            fields = {}
            if operation == "shutdown":
                # The API task timeout is intentionally smaller than the
                # lifecycle's graceful polling budget in production config.
                fields["timeout"] = max(1, int(self.shutdown_task_timeout or self.timeout))
        data = self._request("POST", path, fields)
        if not isinstance(data, str) or not data.startswith("UPID:"):
            raise ProxmoxValidationError("mutating task reply was not a UPID")
        return data

    def task_status(self, upid: str) -> str | None:
        node = urllib.parse.quote(self.node, safe="")
        quoted = urllib.parse.quote(upid, safe="")
        data = self._request("GET", f"/api2/json/nodes/{node}/tasks/{quoted}/status")
        if not isinstance(data, dict) or not isinstance(data.get("status"), str):
            raise ProxmoxValidationError("task status reply was invalid")
        if data["status"] == "running":
            return None
        if data["status"] != "stopped":
            raise ProxmoxValidationError("task status reply had unexpected status")
        exitstatus = data.get("exitstatus")
        if not isinstance(exitstatus, str) or not exitstatus:
            raise ProxmoxValidationError("terminal task missing exitstatus")
        return exitstatus

    def agent_ready(self) -> bool:
        try:
            self._request("POST", self._vm_path() + "/agent/ping", {})
            return True
        except ProxmoxAuthenticationError:
            raise
        except ProxmoxError:
            return False

    def write_manifest(self, manifest: dict) -> None:
        self._request(
            "POST",
            self._vm_path() + "/agent/file-write",
            {
                "file": r"C:\ProgramData\KSARunner\user-inbox\manifest.json",
                "content": json.dumps(manifest, separators=(",", ":"), sort_keys=True),
                "encode": 1,
            },
        )
