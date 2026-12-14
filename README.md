# KSAProxmoxRunner

Stage 1 implementation of the KSA Proxmox runner: a Linux-managed lifecycle controller that can boot VM `1000` from a pinned baseline, deliver one fixed no-op manifest, receive one authenticated interactive callback, and always clean up or block safely.

This repository currently has no sweep, maintenance, GitHub runner, or PR hardware-test functionality. Later stages are explicitly gated on live acceptance in `.agents/plans/proxmox-runner.md`.

- Manual environment setup: `docs/onboarding.md` (draft/manual)
- Operations, cancellation, blocked-state recovery, and security model: `docs/runner-operations.md` (draft/manual)
- Linux service entry point: `python -m linux.runner`
- Windows noop task script: `windows/agent/noop.py`
- Verification: `uv run --locked python -m unittest discover -s tests -v`
