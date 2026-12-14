from __future__ import annotations

import argparse
import json
import signal
import sys
import time

from .alerts import DiscordAlerter
from .config import load_config
from .control import ControlStore, FileLock, LockBusy
from .lifecycle import BlockedLifecycle, LifecycleController
from .proxmox import Proxmox



def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m linux.runner")
    parser.add_argument("--config", required=True)
    parser.add_argument("action", choices=("service", "enqueue-noop", "status", "cancel", "dry-run"))
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except Exception:
        print("configuration invalid", file=sys.stderr)
        return 2

    if args.action == "dry-run":
        print("configuration valid; no Proxmox, Discord, or network service was contacted")
        return 0

    store = ControlStore(config.control_dir)
    if args.action in ("enqueue-noop", "status", "cancel"):
        controller = LifecycleController(config, None, store, alerter=DiscordAlerter(config.discord_token_file, config.discord_channel_id))
        try:
            if args.action == "enqueue-noop":
                print(controller.enqueue_noop())
            elif args.action == "cancel":
                print(controller.cancel())
            else:
                print(json.dumps(controller.status_summary(), sort_keys=True))
            return 0
        except Exception:
            print("control action failed", file=sys.stderr)
            return 1

    lock = FileLock(store.service_lock_path)
    try:
        lock.acquire()
    except LockBusy:
        print("runner service lock is already held", file=sys.stderr)
        return 1
    try:
        proxmox = Proxmox(
            config.proxmox_url,
            config.proxmox_node,
            config.proxmox_token_file,
            ca_file=config.proxmox_ca_file,
            shutdown_task_timeout=max(1, int(min(config.operation_timeout, config.graceful_timeout) / 2) - 1),
        )
        stopping = False

        def terminate(signum, frame):
            nonlocal stopping
            stopping = True

        def stop_requested() -> bool:
            return stopping

        controller = LifecycleController(
            config,
            proxmox,
            store,
            alerter=DiscordAlerter(config.discord_token_file, config.discord_channel_id),
            stop_requested=stop_requested,
        )
        signal.signal(signal.SIGTERM, terminate)
        try:
            controller.reconcile_startup()
        except BlockedLifecycle:
            pass
        while not stop_requested():
            try:
                active = controller.claim_if_due()
                if active:
                    try:
                        controller.run_active(active)
                    except BlockedLifecycle:
                        pass
                else:
                    time.sleep(min(config.poll_interval, 1))
            except Exception:
                # Unexpected controller faults are safety-critical: block rather
                # than continuing to admit work in an unknown state.
                try:
                    controller._block("controller-internal-error")
                except BlockedLifecycle:
                    pass
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
