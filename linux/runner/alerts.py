"""Optional fixed-text Discord alert for blocked lifecycle state."""

from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from pathlib import Path


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

log = logging.getLogger(__name__)


class DiscordAlerter:
    def __init__(self, token_file: str | None, channel_id: str | None, timeout: float = 5.0) -> None:
        self.token_file = token_file
        self.channel_id = channel_id
        self.timeout = timeout

    def blocked(self, reason: str) -> None:
        # The fixed local record is authoritative even when Discord is absent.
        log.error("KSA runner blocked: %s", reason)
        if not self.token_file or not self.channel_id:
            return
        try:
            token = Path(self.token_file).read_text(encoding="utf-8").strip()
            if not token:
                return
            channel = urllib.parse.quote(self.channel_id, safe="")
            request = urllib.request.Request(
                f"https://discord.com/api/v10/channels/{channel}/messages",
                method="POST",
                data=json.dumps({
                    "content": "KSA Proxmox runner is blocked. Manual recovery is required.",
                    "allowed_mentions": {"parse": []},
                }).encode("utf-8"),
                headers={
                    "Authorization": "Bot " + token,
                    "Content-Type": "application/json",
                },
            )
            opener = urllib.request.build_opener(_NoRedirect(), urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=self.timeout) as response:
                response.read(1)
        except Exception:
            log.error("Discord blocked-state notification unavailable")
