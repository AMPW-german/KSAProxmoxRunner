# Stage 1 runner operations (draft/manual)

This is the operating manual for the no-op lifecycle only. It does not authorize later sweep, maintenance, GitHub, or PR stages; those remain gated on live acceptance in the implementation plan.

## What the service does

`/usr/bin/python3 -m linux.runner --config /etc/ksa-runner/runner.toml service` holds the service lock for its whole lifetime. On Linux this is `flock(LOCK_EX|LOCK_NB)` on `service.lock` in the control directory. A second service exits instead of splitting ownership.

The control directory contains:

- `service.lock` — held for the service lifetime;
- `control.lock` — short-held lock guarding every queue/state transition;
- `state.json` — the single queued slot, active run record, blocked record, and last fixed outcome in one atomically replaced JSON file.

Writes use temporary-file rename plus file and directory fsync on Linux. The active record carries UTC epoch timestamps for deadlines, the pinned baseline snapshot name, phase, cancellation flag, ownership flag, and pending mutating operation. It never carries the per-run result bearer token, Proxmox token, or Discord token.

A noop run is admitted only after the operator explicitly enqueues it and only if the complete admission budget fits before the UTC cutoff. Claiming replaces the queued slot with the active record in one locked atomic state update. Queued work is not dropped at cutoff or service shutdown; it carries into the next window. If rollback finishes too late to use the remaining VM-on and cleanup budget, successful cleanup records the deferral and restores the original run ID to the queued slot in the same state transaction. No timer or external event creates work in stage 1.

## Lifecycle and deadlines

For a newly claimed run the controller:

1. Confirms VM `1000` is stopped and the snapshot tree's `current.parent` is the active record's pinned baseline. A powered-on VM or wrong baseline blocks admission without any mutating Proxmox call.
2. Only after that confirmation persists ownership, then rolls back to the pinned baseline.
3. Re-checks cancellation and the remaining VM-on + cleanup budget before start.
4. Starts the VM, waits for QEMU guest-agent ping, writes exactly one fixed noop manifest, and waits for the authenticated interactive callback.
5. On every completion, failure, cancellation, or deadline, reconciles any known task first, requests graceful shutdown, waits a bounded period, force-stops if no mutating task is still in flight and the VM remains running, confirms stopped, rolls back, and confirms both stopped and `current.parent` equals the active record's persisted baseline.

Every rollback/start/shutdown/stop submission first persists pending intent, then persists the returned UPID, waits for terminal task state, clears the pending record only when terminal, and requires exit status `OK`. If a transport failure or crash leaves a pending POST with no UPID, the controller blocks instead of guessing whether the mutation happened. If a UPID is known, restart reconciliation settles that task for the configured bounded interval before cleanup. Restart never redelivers a manifest and never resumes a guest job; it cleans up an owned run using the baseline persisted in the active record, not a changed current config. If ownership was never persisted, reconciliation does not mutate the VM.

If a start task is only confirmed terminal after its deadline, cleanup begins immediately and the manifest is not delivered. Shutdown task failure is allowed to fall back to forced stop only after the task is terminal and the bounded graceful wait expires. Real configuration should use a Proxmox shutdown task timeout lower than the graceful polling budget.

`cancel` removes a queued request or sets cancellation against the exact active run ID. Cancellation is checked before start and while boot/result polling. A mutating task already submitted is always settled before further cleanup. SIGTERM only sets an in-memory stop predicate; the handler performs no file, lock, JSON, or threading-event work. An active run observes that predicate through the normal cancellation checks and cleanup path, while queued-only work is left unchanged for the next service start. The service loop sleeps in bounded one-second slices. systemd's stop timeout must cover graceful shutdown, force stop, rollback, task settlement, and API overhead.

## Results channel

The only endpoint is `POST /noop/result` on the configured management IPv4 and port. The stage-1 bearer token is plain HTTP only on the isolated test-network route; it is not TLS. The body must be exactly the JSON object `{"run_id":"...","type":"noop","result":"ready"}` (key order/whitespace are JSON serialization details; no extra keys or values are accepted). It requires `Authorization: Bearer <per-run-token>`, at most 512 bytes, the exact active run ID, and no replay. Other methods and paths are rejected and request logging is disabled. The token is generated with `secrets.token_urlsafe(32)` for one run and is not persisted.

The receiver is instantiated only for one run, immediately before handoff, and closed before cleanup starts. It uses a single `HTTPServer` server thread and a five-second socket idle timeout, so an unresponsive client cannot stall the controller or create unbounded worker threads. Closing the receiver also shuts down the active socket immediately, interrupting even a partially received request instead of waiting for that idle timeout. HTTP/1.0 closing behavior, exact Content-Length, no transfer encoding, and no duplicate length/authorization headers keep the callback bounded and unambiguous. The management VM firewall must allow this port only from OPNsense WAN `192.168.10.240`; the guest reaches it through NAT and has no direct LAN route.

The guest script receives the fixed results URL from the local root-provisioned scheduled-task argument, not from the manifest. The manifest carries only type, run ID, and token. It watches for complete parseable JSON for a bounded time, sends the fixed callback once, and exits. The task uses `IgnoreNew`, so one manifest cannot be consumed concurrently by multiple instances.

Two deliberate departures from earlier plan wording are intentional:

1. The guest does **not** delete its manifest. The user inbox is read-only to the test account, and the baseline rollback resets the disk instead.
2. Guest-agent ping is only pre-handoff service readiness. The authenticated noop callback from the interactive logon task is the desktop-after-handoff confirmation, because stage 1 has no guest-exec or other pre-handoff desktop signal.

The guest callback value `ready` is only desktop/job readiness evidence. It is not proof of cleanup. The controller's successful last outcome is `ready-cleanup-complete`, recorded only after stopped+rollback+baseline confirmation; a missing result, timeout, cancellation, or blocked record must not be read as a successful run.

Manual live acceptance remains open until all of these are observed on the real VM: a noop reaches `ready-cleanup-complete`; operator cancellation cleans up; a service restart during an owned run reconciles without manifest redelivery; boot/job/deadline failure cleans up or blocks; repeated powered-off snapshot rollback and GPU operation succeed; and Sunshine manually confirms the GPU desktop after a rollback/start cycle. Record those actual observations separately before changing this draft status.

## Blocked state and manual recovery

Blocked state means admission must remain stopped until a human reconciles the VM. There is deliberately no force-clear command. Discord notification is fixed text with `allowed_mentions: {"parse":[]}` and is attempted only for blocked state; the fixed local log record is written whether or not Discord is available. Neither message contains credentials or raw exception bodies.

Manual recovery procedure:

1. Stop the runner service (`systemctl stop ksa-runner`) and confirm the service process exited.
2. Independently inspect Proxmox: confirm VM `1000` power state and that no pending Proxmox tasks for the runner token/VM are still running. Do not rely on controller state alone.
3. While the VM is off, restore/rollback it manually to the intended baseline and confirm the snapshot tree's current parent. If it is running or task state is uncertain, resolve that first by hand.
4. Ensure no queued entry in `state.json` can unexpectedly start. Move `state.json` into a manually created incident archive directory outside the active control directory, preserving timestamps and notes.
5. Only then start the service and use `status` to confirm empty queue, no active run, no blocked record, and the expected last result. If anything is ambiguous, leave the service stopped.

## Credentials and rotation

The Proxmox API token and optional Discord bot token are service-only files loaded by systemd credentials. They must not appear in the repository, shell history, logs, status output, Discord, or the Windows guest. The per-run token exists only in memory on Linux, in the one manifest, and in the guest memory/task run. Rotate the Discord token and Proxmox token if exposure is suspected; record rotation dates outside this document because live values and dates are operator records.

The Discord alert uses only the channel messages endpoint with fixed content and no mentions. There are no Discord commands. Tests must not post live Discord messages.
