# KSA Proxmox runner implementation plan

## Goal

Test KSA mods against a real KSA runtime on the Tiny11 GPU-passthrough VM (Proxmox VM `1000`). A Linux management VM owns the Windows VM's lifecycle; Windows stays powered off outside test and maintenance windows. Three uses, in delivery order:

1. **Borea sweep.** After a new KSA version is installed and validated, start every mod in the Borea inventory once and report which ones still load. Fully local: Linux and Windows talk directly, no GitHub workflow.
2. **Pre-release gate.** A mod repo's release workflow builds the mod, tests that exact artifact on the VM, and publishes only if the test passes. This is the only path that uses GitHub Actions and a self-hosted runner.
3. **PR hardware test.** An optional, non-blocking hardware test of a PR's CI artifact that only runs when I start it.

Supporting work: detect and install KSA updates automatically, keep Windows and Borea current with a daily maintenance boot, publish KSADLLs after a KSA update, rebuild and retest owned mods that a new KSA version broke, and report to Discord.

## Starting point

- Proxmox 9 is freshly installed at `192.168.10.253` with storage configured. `192.168.10.240` to `192.168.10.248` are free for this project on the LAN.
- VM `1000` is a Tiny11 test VM with working GPU passthrough; KSA ran on it manually. Its KSA is outdated and Borea is not installed. It has one user with a simple password, no autologon, and no separate test account. Snapshot rollback has not been tested yet.
- No Linux management VM, OPNsense, runner, or controller code exists yet.
- KSADLLs is published today by `update_ksa_dlls.py` (in `KSAModTools/scripts/`, also vendored under `KSAModTemplate/tooling/`), which copies DLLs, writes `ksa-versions.csv` and `KsaNuGet.props`, then runs `git add`, `git commit -m "Update to KSA v<version>"`, and `git push` with whatever git credentials are configured. It reads DLL versions through Windows `version.dll`, so it must run on Windows.
- `KSAModTemplate` is used by other people's mods too, so nothing specific to this runner goes into it.
- This repo tracks `README.md` and the license. `linux/` exists but is empty. `tiny11-recipe.json` is untracked; leave it alone.
- Single operator (me), working from my Windows PC on the LAN. Personal GitHub account.

## Non-goals

- No GitHub workflow, runner, or GitHub dependency in the sweep or in maintenance.
- No changes to `KSAModTemplate` or `KSAModTools` for the hardware job.
- No multi-operator access model. One SSH user runs the CLI.
- No automatic hardware runs for PR events. Nothing a fork can do boots the VM.
- No per-mod VM restore during the sweep.
- No interactive Discord commands in the first version (the bot is used from the start so they can be added later).
- No scripted Windows install from ISO. Onboarding is done by hand and written down step by step.

## Accepted risks

- **Autologon.** The test account logs on automatically so KSA has a real desktop. Its credential is stored in the baseline. The account is local and non-admin.
- **GPU state is not rolled back.** Snapshots do not cover the passed-through card. Accepted because Borea mods are moderated and everything else is my own code.
- **Shared sweep environment.** All sweep mods run in one boot under one account. One mod could affect another's result or the report.
- **The gate is a regression check, not a security boundary.** The job result is produced inside the guest by the same account that runs the mod under test, so a mod could force a pass.
- **`Administration: write` on mod repos.** Registering runners needs it, and it is effectively repo-admin for the participating mod repos. The PAT lives only on the Linux VM.
- **Admitted GitHub jobs are trusted to be mine.** The controller boots for jobs I triggered in allowlisted repos; it does not review what they run.
- **Unreviewed baseline changes.** KSA updates and OS refreshes become the active baseline, and KSADLLs is published, as soon as the vanilla check passes. Older baselines are kept as fallback.
- **Ahwoo credentials on the Linux VM.** Stored for unattended downloads; never sent to Windows.

## Unverified assumptions

Each has a stage below that checks it. If one fails, stop and revise the plan rather than working around it.

1. Powered-off snapshot rollback works on VM `1000`'s storage, and the GPU survives repeated stop, rollback, and start.
2. A Proxmox 9 API token limited to VM `1000` can do status, power, snapshot create and delete, rollback, and guest-agent file write without the unrestricted guest-agent privilege.
3. An OCR engine runs on this Tiny11 image (the recipe removes language and speech components) and finds **Start** reliably at a fixed resolution. If not, I rebuild the image.
4. Windows Update works on this Tiny11 image and can be paused and resumed by script.
5. A job inside a reusable workflow with `runs-on` set to a per-run label stays queued and is visible through the API until a runner with exactly that label registers in the calling repo; `--no-default-labels` works for a personal repo.
6. Keycloak at `auth.ahwoo.com` issues a token for password login without an interactive challenge, and the token authorizes the game endpoints at `api.ahwoo.com`. Endpoint `api.ahwoo.com/games/0197f25e-1171-7476-944d-fdf8091a8edc/download/latest` is confirmed to exist: it answers 401 without a token.
7. That endpoint answers with small JSON containing `signedUrl` (this is what ahwoo.com does in the browser), and the signed URL's object key carries the versioned setup filename (`setup_ksa_v2026.12.7.6067.exe`). If so, polling it is a cheap version check that never downloads the 2 GB setup.
8. The setup is Inno Setup 6.7.0 (verified in the header of `setup_ksa_v2026.12.7.6067.exe`). Inno supports `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART`, and the maintenance task runs as SYSTEM so there is no UAC prompt. Unverified: the publisher has not disabled silent install, and the installed layout matches the existing one.
9. Blocking `ksa-master1.rocketwerkz.com:8082` from Windows stops the update notice and has no other effect on KSA.
10. Sunshine works from my PC through the OPNsense port forward.
11. Borea's install-with-dependencies, remove, and self-update commands run without prompts. Listing is confirmed: `borea search --type mod --json id`.
12. A sweep takes about 5 minutes per mod. Measure the real number; the sweep carries over the nightly shutdown if needed.

Confirmed and no longer open: all owned mods are in the Borea inventory; the KSA log line `INFO Application Initialization Complete` marks a finished load.

## Architecture

| Component | Owns | Must not do |
| --- | --- | --- |
| Linux controller (service on the management VM) | VM lock and deadlines, Proxmox calls, job handoff, result intake, GitHub polling and runner registration, KSA update checks and downloads, KSADLL publication, rebuild dispatch, Discord | Run mod or PR code; expose a general command endpoint; register itself as a GitHub runner |
| Maintainer CLI (over SSH from my PC) | Fixed requests: status, sweep, update retry, baseline rollback, maintenance enter/exit, pause/resume | Accept arbitrary commands or VM IDs |
| Windows guest agent tasks | Pick up one job manifest per boot and run it: sweep, smoke, GitHub runner, or maintenance | Reach Proxmox or the LAN; hold GitHub, Proxmox, Discord, or Ahwoo credentials |
| Mod repo workflows | Build, release, and a call to the hardware-test workflow in this repo | Receive any controller credential |

Repository layout (proposed, nothing exists yet):

- `linux/` - controller, CLI, systemd units, Discord reporting.
- `windows/agent/` - logon and startup tasks that pick up job manifests.
- `windows/test/` - KSA launch, OCR, log watching, sweep loop, result reporting.
- `windows/maintenance/` - OS refresh, KSA install, Borea self-update, KSADLL export.
- `provision/` - Linux install script and Windows harness install script.
- `.github/workflows/` - reusable hardware-test workflows that my mod repos call.
- `docs/onboarding.md` - how the management VM, OPNsense, and VM `1000` were set up.
- `docs/runner-operations.md` - credentials, rotation, manual recovery.
- `tests/` - controller unit tests with fake Proxmox, GitHub, and guest clients.

Python with `uv`, `pyproject.toml`, and a committed `uv.lock` on both sides. PowerShell and shell only for OS setup.

### Linux to Windows: job handoff

- [ ] Install the QEMU guest agent in the baseline. The controller uses it for readiness, shutdown, and file write only; no guest-exec.
- [ ] Create two inbox directories writable only by SYSTEM: one readable by the test account, one for elevated maintenance work.
- [ ] Register a scheduled task that runs at logon of the test account, in its interactive desktop. It waits for a manifest in the user inbox, deletes it, and runs the fixed handler for its type (`sweep`, `smoke`, `github-runner`).
- [ ] Register a second scheduled task that runs at startup as SYSTEM and handles only `maintenance` manifests from the elevated inbox.
- [ ] After boot, the controller waits for guest-agent readiness, then writes exactly one manifest with the guest agent's file write. The manifest carries the job type, typed parameters, a per-run ID, and a per-run token. No paths, commands, or scripts.
- [ ] For `github-runner`, the manifest also carries the repo URL, the per-run label, and the registration token. The logon task runs `config.cmd --ephemeral --no-default-labels --labels <label> --unattended`, then `run.cmd` in the desktop session.
- [ ] Verify the registration token does not appear in Proxmox task logs, guest logs, or GitHub logs.

### Windows to Linux: results channel

- [ ] The controller listens on one port on `192.168.10.241`. Windows reaches it through OPNsense, so the management VM accepts that port only from `192.168.10.240`.
- [ ] Requests must carry the current run's ID and token. The controller rejects anything else and anything outside an active run.
- [ ] Endpoints are fixed: progress event, final result, download of a staged maintenance input, upload of maintenance outputs. Bounded sizes and a small validated schema.
- [ ] Treat everything received as untrusted data: never execute or interpolate it, and suppress Discord mentions when reporting it.
- [ ] Missing or malformed results are an infrastructure error, never a pass.

### Network

Windows may reach the internet and the controller's results port. It may not reach Proxmox, the LAN, or anything else. OPNsense is new infrastructure here and doubles as my firewall learning project; it routes only the test network, not the house.

| Thing | Address |
| --- | --- |
| Proxmox host | `192.168.10.253` (existing) |
| OPNsense WAN, on the LAN bridge | `192.168.10.240` |
| Linux management VM, on the LAN bridge | `192.168.10.241` |
| Test network, on a new bridge with no physical port | `10.10.10.0/24`, OPNsense at `.1`, Windows at `.10` |

- [ ] Create the internal bridge and the OPNsense VM with one NIC on each bridge. Follow OPNsense's virtualization guidance for NIC type and offloads.
- [ ] Move VM `1000`'s only NIC to the internal bridge. With OPNsense down, Windows has no connectivity at all.
- [ ] Keep the management VM and Proxmox on the LAN so they do not depend on OPNsense.
- [ ] Configure the test interface: static address for Windows, DNS from OPNsense, IPv4 only. Outbound NAT to the WAN address. Turn off "block private networks" on WAN, since the WAN is my LAN.
- [ ] Test-network rules, in order: allow `192.168.10.241` on the results port; block a host alias for `ksa-master1.rocketwerkz.com` on TCP 8082; block all private and link-local destinations, including OPNsense's own admin interface; allow the rest.
- [ ] Port-forward Sunshine from my PC's address only to Windows. No forwarding from the internet.
- [ ] Restrict the OPNsense admin interface to my PC and the Proxmox console.
- [ ] Start OPNsense at host boot before the management VM.
- [ ] Verify from inside Windows: Proxmox API, the management VM's SSH, my PC, the router's admin page, and OPNsense's admin page are unreachable; GitHub and Borea are reachable; KSA shows no update notice.

The 8082 rule exists so the game makes no requests to the KSA master server and cannot show "update available". The controller's own update check runs on Linux and is not affected.

### VM lifecycle

One lock covers every use of the VM, including maintenance. Every run follows the same steps:

1. Take the lock. Confirm the VM is off and on the expected snapshot.
2. Roll back to the active baseline and start the VM.
3. Wait for guest-agent and desktop readiness, then write the manifest.
4. Track boot, job, and total VM-on deadlines separately.
5. On completion, failure, cancellation, or deadline: request guest shutdown, force stop after a bounded wait, confirm the VM is off, roll back to the baseline, release the lock.

- [ ] Persist the lock, current run, and deadlines so a service restart reconciles an orphaned VM instead of starting new work.
- [ ] Make cleanup idempotent. If off-and-rolled-back cannot be confirmed, block new work and alert on Discord.
- [ ] Stop admitting work early enough to finish before Proxmox's nightly shutdown; carry queued work over to the next day.
- [ ] Document manual recovery, including how to pause the controller first.

### Test harness

- [ ] Fix resolution, scaling, and language for the test desktop. Confirm KSA renders on the passed-through GPU with no Sunshine client attached.
- [ ] Launch `StarMap.exe` with its own directory as the working directory (it reads `StarMapConfig.json` from there). Never start `KSA.exe` directly.
- [ ] Use OCR on a screenshot to find and press **Start**; confirm the click changed the screen. This is the only OCR use.
- [ ] Detect "loaded" from the KSA log line `INFO Application Initialization Complete`, then require the process to stay alive and responsive for a short fixed time and take a final screenshot.
- [ ] Classify each result: passed, launch crash, load timeout, menu not recognized, setup failure, not run.
- [ ] For every run, passed or failed, upload the final screenshot, exit status, and log tail to the controller. A pass alone does not prove the game looked right.
- [ ] Keep these on the controller with a fixed retention period and a size cap. Nothing sensitive goes to public Actions logs.

## Borea sweep (local)

Trigger: a new KSA baseline was promoted, or I run `sweep` from the CLI. Not a Borea-only update, an OS refresh, or any GitHub event. One boot, no restore between mods. Borea does all mod management.

- [ ] Run the vanilla load check first. If it fails, abort and report an infrastructure failure rather than mod failures.
- [ ] Get the inventory with `borea search --type mod --json id`.
- [ ] Take the exact install, remove, and self-update commands from `borea --help` on the VM and record them in the onboarding doc.
- [ ] For each mod: have Borea install it with its dependencies, run the load check, close KSA, have Borea remove everything, then continue. Budget about 5 minutes per mod.
- [ ] Send a progress event to the controller after each mod so partial results survive a guest crash.
- [ ] If the guest dies or hangs, restore, boot again, and resume after the mod that was running. Give up after a small fixed number of restarts and mark the rest not run.
- [ ] Persist sweep progress per KSA version so a controller restart or the nightly shutdown resumes the same sweep instead of starting another. A newer KSA version replaces a sweep that has not started yet.
- [ ] Post one Discord summary per sweep: KSA build, Borea version, counts per result class, and the failing mods.

## Onboarding documentation

Setup is done by hand once. Write each step into `docs/onboarding.md` as it is performed, with the exact settings used and no secret values, so it can be repeated after I have forgotten the details.

- [ ] Management VM: OS install, address, service user, controller install, systemd units, credential storage.
- [ ] OPNsense: VM settings, interfaces, every rule and alias, the Sunshine port forward, how to reach the admin interface.
- [ ] VM `1000` accounts: replace the simple password on the existing admin account; create a dedicated non-admin local test account; enable autologon for the test account only.
- [ ] VM `1000` software: GPU driver, virtual display driver and fixed resolution, Sunshine, QEMU guest agent, Visual C++ 2015-2022 Redistributable (x64), .NET 10 runtime for StarMap, KSA, StarMap, Borea, the OCR engine, Python with `uv`, and the harness from this repo.
- [ ] VM `1000` configuration: inbox directories and their permissions, the two scheduled tasks, Windows Update paused, static network settings, runner binaries present but not registered.
- [ ] Proxmox: VM `1000` hardware settings, storage and snapshot type, the API token's role and ACL, start order.
- [ ] Record how to take the first baseline snapshot and how to recover by hand when the controller is stopped.

## Baseline maintenance

All maintenance boots hold the VM lock and never have a runner or test job active. Every candidate is validated the same way: shut down, take a powered-off snapshot, boot it, run the vanilla load check, shut down, and roll back to the snapshot so the check leaves no trace. A candidate that passes becomes the active baseline automatically. A candidate that fails is reported on Discord and the active baseline stays unchanged.

### KSA update (automatic, checked every 30 minutes)

Uses the same full setup downloads as the manual flow on ahwoo.com (`GET /games/<KSA game id>/download/latest` with an account token answers JSON with `signedUrl` to the Inno installer). No delta patching anywhere: every update is a complete installer, installed over the existing one. The KSA game ID is `0197f25e-1171-7476-944d-fdf8091a8edc` (confirmed public at `api.ahwoo.com/games/<id>`).

- [ ] A systemd timer requests `/games/<id>/download/latest` every 30 minutes without following the signed URL, and parses the version out of the setup filename in the URL (assumption 7). If the filename does not match the expected pattern, report unknown version instead of guessing. A failed check means unknown, not up to date; report repeated failures on Discord.
- [ ] On a new version, download the full setup (about 2 GB) from the signed URL on Linux into a private temporary path, then move it into a versioned store. Keep only the setups the active and fallback baselines need.
- [ ] Wait only for the current lock holder to finish, then start a maintenance boot ahead of other queued work.
- [ ] In that boot: download the staged setup over the results channel and run it as SYSTEM with `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART` (assumption 8); verify success by reading the installed `KSA.dll` version resource and comparing it to the expected version. Inno verifies its own data during installation, so a corrupt download fails here rather than silently.
- [ ] In the same boot: run Borea's self-update so a pending Borea update is included; run `update_ksa_dlls.py --no-git --no-wait` from a pinned `KSAModTools` revision against a scratch KSADLLs directory; upload the DLLs, `ksa-versions.csv`, and `KsaNuGet.props` to the controller.
- [ ] Validate the candidate. On a pass: publish KSADLLs, switch the baseline, and start the sweep, in that order, without waiting for me.
- [ ] Publish KSADLLs from a clone on Linux: check file names against the expected set and the KSA version in `ksa-versions.csv`, replace the files, then commit as `Update to KSA v<version>` and push with the PAT, matching what the script does today.
- [ ] If the download, install, export, validation, or publication fails, do not retry that KSA version automatically. Report it and wait for `update retry` from the CLI or a newer version.
- [ ] Expose the staged setups read-only to my main PC on the LAN, so manual installs use the same verified files. The test network cannot reach that share.

### Daily maintenance boot (automatic)

- [ ] Once a day, boot the baseline with a `maintenance` manifest: resume Windows Update, install updates, reboot as needed, pause updates again, run Borea's self-update, shut down.
- [ ] If neither Windows nor Borea changed, roll back and stop. Otherwise validate and promote the candidate as above.
- [ ] A Borea-only or OS-only change does not start a sweep.

### Baseline retention

- [ ] Keep the active baseline, the three before it, the newest baseline at least a week old, the newest at least a month old, and the last baseline of the previous KSA version.
- [ ] Delete other snapshots after each promotion. Never delete a snapshot the VM is currently on.
- [ ] `baseline rollback <name>` in the CLI makes an older kept baseline active again and pauses automatic updates until I resume them.

### Manual maintenance

- [ ] `maintenance enter` takes the lock after active work finishes and boots the baseline with no manifest. I use Sunshine or the Proxmox console.
- [ ] `maintenance exit` shuts down and either discards the changes or validates and promotes them as a candidate.
- [ ] An open maintenance session survives controller restarts and the nightly shutdown; job admission and automatic updates stay blocked until I exit.

## Pre-release gate (GitHub)

The hardware job is defined once in this repo as a reusable workflow. My mod repos call it from their own workflow, so build, test, and release stay one run and the release job uses the artifact the test used. `KSAModTemplate` is not changed.

- [ ] Add `.github/workflows/hardware-test.yml` here with `on: workflow_call`. Inputs: the artifact name and an optional mod-specific test command. It owns everything about the hardware job: `runs-on` set to `ksa-hw-<run_id>-<run_attempt>`, read-only token permissions, no secrets, timeout, artifact download, and the call to the harness installed in the baseline.
- [ ] In each of my mod repos, add a job that calls this workflow at a pinned ref after `build-package`, and make `release` need both. Failure, cancellation, or timeout blocks the release.
- [ ] A called workflow runs in the calling repo, so the job queues in the mod repo and the controller registers the runner there. This repo must stay public for the call to work.
- [ ] The controller polls queued runs in each allowlisted mod repo. It admits a job only if the repo is allowlisted, the event is `push` or `workflow_dispatch`, the triggering actor is me, and the job's label matches its own run ID and attempt.
- [ ] For an admitted job: run the normal lifecycle with a `github-runner` manifest, minting the registration token for that repo just before handoff.
- [ ] Confirm the expected job, not just any job, goes in progress. Poll it to completion; a GitHub job timeout is a second guard, not the power timer.
- [ ] On cleanup, cancel the run if it is unfinished and remove any leftover runner registration.
- [ ] Jobs queued across the nightly shutdown are served the next day; GitHub fails a job that waits more than 24 hours. Admitted jobs are served in order with sweep and maintenance work behind the same lock.
- [ ] Pilot on one mod repo before adding the call to the others.

## PR hardware test

- [ ] Add `.github/workflows/hardware-pr.yml` here with `on: workflow_call` and inputs for the PR number and the reviewed head SHA.
- [ ] Its first job runs on a GitHub-hosted runner: check that the SHA is still the PR head and find the successful CI run and artifact for that SHA. If either check fails, the run ends before any hardware job queues.
- [ ] Its hardware job downloads that CI artifact and runs the same harness as the gate. It is not a required check and never feeds a release.
- [ ] In each of my mod repos, add a small `workflow_dispatch` workflow that passes the two inputs to it. I start it; nothing starts it automatically.
- [ ] Runs triggered by `pull_request` events are never admitted by the controller, whoever starts or reruns them.

## Rebuild after a KSA update

- [ ] After a sweep, for each owned mod that failed while vanilla passed, dispatch that mod's workflow once per mod and KSA build with `workflow_dispatch`. KSADLLs is already published by promotion.
- [ ] The dispatched run builds on a GitHub-hosted runner and queues its own `hardware-test` job, which the controller serves like any gate job. Dispatched runs never release.
- [ ] Check that the build used the KSA version under test (from `ksa-versions.csv`); otherwise report a mismatch instead of a result.
- [ ] Report on Discord per mod: rebuild fixed it, build failed, or still failing. Report a fix as a warning, since the published release is still broken.
- [ ] Never dispatch rebuilds for vanilla, harness, or third-party failures.

## Credentials

| Credential | Where | Scope |
| --- | --- | --- |
| Proxmox API token | Linux service only | Privilege-separated token with ACLs on VM `1000` only: status, power, snapshot create and delete, rollback, guest-agent status and file write. Verify TLS. Not `root@pam`. |
| GitHub fine-grained PAT | Linux service only | Resource owner: my account. Selected repositories only. See permissions below. Set an expiry and note the rotation date in the operations doc; report authentication failures on Discord. |
| Runner registration token | Minted per job, passed in the manifest | Expires after one hour, used once by an ephemeral runner. |
| Per-run token | Minted per boot, passed in the manifest | Authenticates the results channel for that run only. |
| Discord bot token | Linux service only | Send messages in one channel. No Proxmox or maintenance commands through Discord. |
| Ahwoo login | Linux service only | Logs in at Keycloak `auth.ahwoo.com` and uses the token against `api.ahwoo.com` only. Never sent to Windows or written to logs. |

Fine-grained PAT permissions:

| Repositories | Permission | Used for |
| --- | --- | --- |
| Participating mod repos | Administration: read and write | Create registration tokens; list and delete runners |
| Participating mod repos | Actions: read and write | List runs, jobs, and artifacts; cancel runs; dispatch rebuilds |
| Participating mod repos | Metadata: read | Required by GitHub |
| `KSADLLs` | Contents: read and write | `git push` of the DLLs, `ksa-versions.csv`, and `KsaNuGet.props` over HTTPS |
| `KSADLLs` | Metadata: read | Required by GitHub |

`KSAProxmoxRunner` needs no permission. No credential is stored in any mod repo. The mod builds keep reading KSADLLs with their existing secrets.

- [ ] Store credentials in service-only storage on Linux, outside the repo checkout. Test that none appear in logs or Discord output.

## Implementation order and verification

Do not change Proxmox, GitHub settings, or other repos until implementation is authorized. Numbers in brackets are the assumptions each stage settles.

| Stage | Delivers | Verification |
| --- | --- | --- |
| 1. VMs, network, lifecycle | Management VM, OPNsense, VM `1000` onboarding and its documentation, Proxmox token, controller lifecycle with a no-op manifest | `uv run --locked python -m unittest discover -s tests -v` with fakes for lock, deadlines, restart, and nightly shutdown. On the real VM: repeated restore, boot, no-op, shutdown, rollback [1, 2]. Network checks from inside Windows, and no connectivity with OPNsense stopped [9, 10]. |
| 2. Test harness | Launch, OCR Start, log load detection, results channel, vanilla check, run artifacts | Vanilla passes; menu-only, load timeout, crash, and OCR mismatch are reported as distinct results [3]. Screenshot and log tail arrive for a passing run too. Measure cycle time [12]. |
| 3. Maintenance and updates | Validation and auto-promotion, daily boot, retention, 30-minute KSA check, Ahwoo setup download, KSADLL export and publication, CLI | Daily boot promotes only after a passing check and is skipped when nothing changed [4]. A KSA update runs end to end without me, with KSADLLs pushed to a test repo first [6, 7, 8]. A failed update leaves the baseline unchanged and is not retried. Retention keeps the weekly and monthly baselines. |
| 4. Borea sweep and Discord | Sweep loop, resume, report | A few mods first, then the full inventory [11]. Kill the guest mid-sweep and confirm it resumes. A promoted KSA update starts exactly one sweep. Summary arrives in a test channel. |
| 5. Pre-release gate | PAT, polling, runner handoff, reusable workflow, pilot mod | `actionlint` on the workflows. Pilot: passing test releases the tested artifact; failing or timed-out test blocks release; a job from an unlisted repo or a `pull_request` run never boots the VM [5]. |
| 6. Rebuild after KSA update | Rebuild dispatch and report | One controlled failure leads to one rebuild, one retest, and no release. |
| 7. PR hardware test | Reusable PR workflow and caller | A stale SHA ends before the VM boots; a current SHA runs exactly that CI artifact once. |

- [ ] Accept each stage only when success, cancellation, guest death, and deadline all leave Windows off on the active baseline, or blocked with an alert.

## References

- [GitHub: self-hosted runner REST API and required permissions](https://docs.github.com/en/rest/actions/self-hosted-runners)
- [GitHub: ephemeral runners](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#ephemeral-runners-for-autoscaling)
- [GitHub: how reusable workflows use runners](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations#how-reusable-workflows-use-runners)
- [GitHub: secure use of self-hosted runners](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners)
- [Proxmox: user management and API token permissions](https://pve.proxmox.com/pve-docs/chapter-pveum.html)
- [Proxmox: VM, guest agent, and snapshot commands](https://pve.proxmox.com/pve-docs/qm.1.html)
- [OPNsense: virtualization guidance](https://docs.opnsense.org/manual/virtuals.html)
