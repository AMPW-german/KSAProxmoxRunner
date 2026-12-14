"""Interactive noop handler installed in the Windows test guest.

The only configurable network value is the fixed controller results URL passed
as a task argument by provisioning. The manifest supplies only the run identity
and per-run bearer token. This script intentionally has no command execution.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

MANIFEST_PATH = Path(r"C:\ProgramData\KSARunner\user-inbox\manifest.json")
WATCH_SECONDS = 300.0
MAX_MANIFEST_BYTES = 4096


def read_complete_manifest(deadline: float) -> dict:
    while time.monotonic() < deadline:
        try:
            raw = MANIFEST_PATH.read_bytes()
            if len(raw) > MAX_MANIFEST_BYTES:
                raise ValueError("manifest too large")
            value = json.loads(raw.decode("utf-8"))
            if (
                isinstance(value, dict)
                and set(value) == {"type", "run_id", "token"}
                and value["type"] == "noop"
                and isinstance(value["run_id"], str)
                and isinstance(value["token"], str)
            ):
                return value
        except (FileNotFoundError, PermissionError, OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            pass
        time.sleep(1.0)
    raise SystemExit("manifest did not become available")


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not argv[1].startswith("http"):
        print("usage: noop.py <fixed-results-url>", file=sys.stderr)
        return 2
    manifest = read_complete_manifest(time.monotonic() + WATCH_SECONDS)
    body = json.dumps(
        {"run_id": manifest["run_id"], "type": "noop", "result": "ready"},
        separators=(",", ":"),
    ).encode("utf-8")
    request = urllib.request.Request(
        argv[1],
        method="POST",
        data=body,
        headers={
            "Authorization": "Bearer " + manifest["token"],
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        },
    )
    opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            if response.status != 204:
                return 1
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
