# Stage 1 onboarding (draft/manual)

This document is the operator checklist for the first lifecycle stage. It is deliberately marked draft/manual: nothing here is evidence that the live Proxmox VM, GPU snapshot rollback, token privileges, OPNsense rules, Sunshine path, or Windows image have been accepted. Stage 1 is gated on the live acceptance checks in `.agents/plans/proxmox-runner.md`; do not mark those assumptions complete from unit tests.

## Addresses and host placement

| Component | Address | Placement |
| --- | --- | --- |
| Proxmox host | `192.168.10.253` | existing LAN bridge |
| OPNsense WAN | `192.168.10.240` | LAN bridge |
| Linux management VM | `192.168.10.241` | LAN bridge |
| Test network | `10.10.10.0/24` | new isolated bridge with no physical port |
| OPNsense test interface | `10.10.10.1` | isolated bridge |
| Windows test VM `1000` | `10.10.10.10` | isolated bridge only |

The management VM and Proxmox remain on the LAN and must not depend on OPNsense. VM `1000` has exactly one NIC, moved to the isolated bridge. With OPNsense stopped, Windows must have no connectivity. Disable IPv6 on the test interface or block all IPv6 there; do not leave an unreviewed IPv6 path.

## Manual operator record for virtual machines

Record actual observed values here when onboarding is performed. These are intentionally blank fields, not facts invented by this repository.

| Item | Operator record |
| --- | --- |
| Proxmox node name | |
| Management VM ID / CPU / memory / disk / storage / NIC type | |
| OPNsense VM ID / CPU / memory / disk / storage / NIC type and offload settings | |
| VM `1000` CPU / memory / machine / BIOS / disk / storage / snapshot type | |
| VM `1000` GPU PCI IDs, ROM settings, display settings, and USB devices | |
| VM `1000` qemu-guest-agent version | |
| First baseline snapshot name and creation date | |
| Sunshine version and port set | |

VM `1000` host autostart must be disabled. The runner owns power operations; Proxmox must not boot it independently after host startup. OPNsense starts before the management VM if the test network is needed, but the controller must still refuse work safely if networking is absent.

## Proxmox API user and token

Create a dedicated, privilege-separated Proxmox user and API token. Do not use `root@pam`. Put ACLs only on VM `1000` for both the user and its token, with exactly the stage-1 privileges:

- `VM.Audit`
- `VM.PowerMgmt`
- `VM.Snapshot`
- `VM.Snapshot.Rollback`
- `VM.GuestAgent.Audit`
- `VM.GuestAgent.FileWrite`

The token must be able to read its own task status. Validate that manually as part of live acceptance. The runner never uses guest-exec and must not receive unrestricted guest-agent privileges.

The client uses normal TLS certificate verification. Either install a publicly trusted certificate on Proxmox or place the private CA chain in the configured `ca_file`; do not work around verification failures by disabling verification. The example IP URL is valid only when that IP address is in the certificate SAN. Otherwise use a trusted DNS hostname matching the certificate, with the optional private CA chain when needed.

Important limitation: Proxmox `VM.GuestAgent.FileWrite` permits writes to arbitrary guest files for anyone holding it. This client deliberately uses only the fixed path `C:\ProgramData\KSARunner\user-inbox\manifest.json`; the API privilege itself is broader than the client behavior. Keep the token service-only and ACL-scoped because of that limitation.

Snapshot creation/deletion validation is an operator checklist item in this stage, not automation:

- confirm powered-off rollback works on the actual storage;
- confirm the GPU and display pipeline survive repeated stop, rollback, and start;
- confirm snapshot create/delete permissions separately before later maintenance stages need them;
- confirm the token cannot mutate any other VM.

## Linux management VM

Perform OS installation manually and record the exact installer choices. Use static IPv4 `192.168.10.241` and the site DNS/default gateway. Create a locked service account `ksa-runner` with no password login.

Install Python 3.11 or newer and `uv`, then copy this repository to the operator-owned `/opt/ksa-proxmox-runner` path expected by the example unit (or deliberately edit `WorkingDirectory` before installing the unit). The checkout is not service-writable. Copy `linux/runner.toml.example` to `/etc/ksa-runner/runner.toml`, review every value, and keep it root-owned. Put secret token values in `/etc/ksa-runner/proxmox-api-token` and `/etc/ksa-runner/discord-bot-token`, root-owned mode `0400`; the files contain only the token strings and are never committed. Discord alerting is optional in the controller configuration, but because the example unit always names the credential, create an empty root-owned `discord-bot-token` file when Discord is not used.

Install `linux/systemd/ksa-runner.service` into systemd, then inspect it before enabling. The unit uses `StateDirectory=ksa-runner` for `/var/lib/ksa-runner`, `LoadCredential` for both tokens, restrictive filesystem and address-family settings, and `TimeoutStopSec=1200`. That 20-minute service stop budget must exceed the configured graceful shutdown + forced stop + rollback + task settlement/API-overhead budget; with the example values 20 minutes is the documented budget. If timeouts are changed, recalculate and change the unit deliberately.

Fixed operator actions are run as the service user, normally by root with `runuser -u ksa-runner --` or an equivalent systemd mechanism:

```sh
cd /opt/ksa-proxmox-runner
runuser -u ksa-runner -- /usr/bin/python3 -m linux.runner --config /etc/ksa-runner/runner.toml dry-run
runuser -u ksa-runner -- /usr/bin/python3 -m linux.runner --config /etc/ksa-runner/runner.toml status
runuser -u ksa-runner -- /usr/bin/python3 -m linux.runner --config /etc/ksa-runner/runner.toml enqueue-noop
runuser -u ksa-runner -- /usr/bin/python3 -m linux.runner --config /etc/ksa-runner/runner.toml cancel
```

`dry-run` validates TOML shape and budgets only. It does not contact Proxmox, Discord, or any network service. There is intentionally no force-clear-blocked CLI command.

## OPNsense manual configuration

Follow OPNsense virtualization guidance for NIC type and offloads and record the choices above. Give OPNsense one NIC on the LAN bridge and one on the isolated test bridge. Configure the WAN interface as static IPv4 `192.168.10.240`; because that WAN is the house LAN, turn off the stock “block private networks” behavior only after the test-network rules below are in place. Configure the test interface as static IPv4 `10.10.10.1/24`, outbound NAT to the WAN address, and no DHCP unless DHCP is intentionally needed. Windows uses static IPv4 `10.10.10.10`, gateway `10.10.10.1`, and DNS `10.10.10.1`.

Test-interface IPv4 rules, in order:

1. Allow Windows test hosts to use OPNsense DNS (UDP/TCP 53 to `10.10.10.1`) before the private-destination block. If DHCP is enabled, allow only the required DHCP traffic before that block too; with static addressing DHCP is not needed.
2. Allow TCP from the test network to `192.168.10.241` on the configured results port only (example `8765`). On the management VM host firewall, accept that port only when the source is OPNsense WAN `192.168.10.240`.
3. Block TCP `8082` to a host alias resolving `ksa-master1.rocketwerkz.com`, so the game cannot reach its update notice endpoint. Re-resolve and review this alias manually; DNS resolution is operational data, not a promise.
4. Block all private and link-local destinations, including OPNsense's own admin interface and the LAN. This must cover Proxmox `192.168.10.253`, the management VM except the one port above, the operator PC, and RFC1918/link-local space.
5. Allow remaining outbound IPv4.

Block or disable IPv6 separately; the private-destination IPv4 rule is not an IPv6 policy. Restrict the OPNsense admin interface to the operator PC and Proxmox console access path. Port-forward Sunshine only from the operator PC's source address to Windows; do not expose it to the internet. Sunshine is a deliberate convenience/security tradeoff: it provides an interactive GPU desktop but expands the exposed service surface, so keep the source restriction, use strong authentication, and record the manual validation.

Manual network acceptance checks from inside Windows, with OPNsense running: Proxmox API, management VM SSH, operator PC, house router admin, and OPNsense admin are unreachable; GitHub/Borea are reachable; the results port is reachable only as expected; KSA shows no update notice. Repeat with OPNsense stopped and confirm Windows has no connectivity.

## Windows VM onboarding

VM `1000` is onboarded manually. Replace the simple password on the existing administrative account. Create a dedicated non-admin local test account and enable autologon only for that account. Install or validate: GPU driver, virtual display driver and fixed resolution/scaling/language, Sunshine, QEMU guest agent, Visual C++ 2015-2022 x64 redistributable, .NET runtime required by StarMap, KSA, StarMap, Borea, OCR engine (later stage), Python with `uv`, and this repository's `windows/agent/noop.py` through `provision/install-noop.ps1` after reviewing the script.

The provisioning script creates:

- `C:\ProgramData\KSARunner\agent` with the noop script, readable/executable but not writable by the test account;
- `C:\ProgramData\KSARunner\user-inbox`, writable only by SYSTEM/Administrators and read-only to the test account;
- empty `C:\ProgramData\KSARunner\maintenance-inbox`, SYSTEM/Administrators only;
- one interactive logon task `KSARunner-Noop` for the test account, run limited, `IgnoreNew`, with the fixed results URL as a task argument.

No elevated maintenance task is installed in stage 1. The noop task has no command channel and cannot modify installed code. Pause Windows Update manually for the baseline and record how it was paused.

Copy-paste bootstrap shape, after installing Python for all users and verifying the executable path yourself:

```powershell
cd C:\path\to\KSAProxmoxRunner
.\provision\install-noop.ps1 `
  -TestUser "$env:COMPUTERNAME\ksa-test" `
  -ResultsUrl 'http://192.168.10.241:8765/noop/result' `
  -PythonExe 'C:\Program Files\Python313\python.exe'
```

Use the actual verified all-user Python executable; do not assume the example versioned path exists. The stage-1 bearer token travels over plain HTTP only on the isolated test-network route to the fixed management IP/port. The inbox must be empty when the clean baseline snapshot is taken; provisioning refuses to continue over an existing manifest so a stale handoff is not baked into the baseline.

Take the first powered-off baseline snapshot only after the installation is validated. Record the exact snapshot name in `runner.toml` as `[proxmox].baseline`. Manually test repeated stop, rollback, start, GPU operation, and idempotent recovery before live acceptance. Confirm Proxmox host autostart for VM `1000` is disabled.

## Schedule

The controller uses a same-day UTC window (`opening_utc` before `cutoff_utc`). Choose the cutoff with enough margin before Proxmox's nightly shutdown or operator curfew. `admission_budget` is explicit and must be at least operation timeout (used for the initial rollback) + power timeout + cleanup budget. The power timeout must cover boot plus job time, and the cleanup budget must cover shutdown task time, task-settlement waits, graceful wait, forced stop, rollback, and additional API overhead margin. A run is claimed only when the whole admission budget still fits before cutoff; otherwise queued work remains in `state.json` and carries to the next opening. The example config uses 08:00-22:00 UTC and a 1600-second admission budget, but the operator must derive the real margin from the measured boot and cleanup time.
