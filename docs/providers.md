# Provider accounts and device ownership

Each provider has a private inventory of worker identities. An
enrolled device is one worker UUID. A name, machine, guest or IP address can
be shared by several identities. Revoking a device disables that UUID.

## Prepare the controller and launcher

Back up PostgreSQL and stop old controllers before running `alembic upgrade head`.
Revision `0009` records execution profiles. Revision `0008` adds remote control state to each worker and preserves existing
credentials, jobs and allocations. Upgrade the controller before the workers.
Existing unowned workers can be linked once. Run the new controller
on a trusted network. Use HTTPS outside a loopback lab. Job and attempt APIs
and metrics are still open, and anyone who can reach signup can create an
account. This deployment is intended for trusted participants.

Use the [native launcher](installers.md) built from the current source, or run
`python3 installers/build.py portable` and substitute
`python3 -I dist/mesh-service.pyz` for `mesh-service`. On Windows substitute
`& "$env:LOCALAPPDATA\Programs\MeshCompute\mesh-service.cmd"` in PowerShell.
Update older installations and run `mesh-service upgrade` to refresh their
private worker runtime.

## Provider dashboard

Start the [local controller](../README.md#run-locally) and open
[MeshCompute](http://127.0.0.1:8000/) or `/dashboard` in a modern browser.
Use HTTPS on a trusted network outside localhost. If you use a reverse
proxy, preserve the original Host and scheme and trust forwarded headers
only from that proxy. Serve the UI and API on the same origin.

Choose **Create account** or sign in with the credentials you use for
`mesh-service provider`. A session lasts up to 12 hours. Use the sign-out
button next to your username to end it. Tabs on the same origin share the
cookie. If you change accounts in another tab, reload the old tab.

### Monitor the fleet

- **Overview** shows up to five devices and summarizes the full inventory.
  CPU and memory show the available share of the contribution from healthy
  devices. A worker already executing its one allowed job can have spare
  capacity. The scheduler also checks runtime compatibility.
- **Host utilization** samples every five seconds while the tab is visible.
  The chart averages the CPU usage and used-memory percentages of devices
  with fresh telemetry, including paused hosts. On macOS and Windows this
  describes the Linux guest. The time selector shows up to 15 minutes of
  samples collected in this tab. Reloading clears the history.
- **Devices** lets you search by name, ID, architecture or engine and filter
  by effective state. Open a row to see the full worker ID, last heartbeat,
  agent version, runtime and physical, contributed, reserved and allocatable
  resources. A dash in the usage columns means no fresh reading.
- During a controller outage, the console labels the last successful update
  and backs off to one retry per minute. Use **Refresh** to check sooner.
  The [local commands](installers.md#operate-and-remove) remain available offline.

### Remote controls

Open a device in **Overview** or **Devices**. Verify its name and worker ID.
The enrolled worker must be running the updated background service or
`mesh-worker run`, using HTTPS or loopback. Older agents, heartbeat-only
agents and `work-once` do not accept requests. The console waits for a
heartbeat less than 15 seconds old before offering controls.

| Action | Effect on this device |
| --- | --- |
| **Pause** | Stop taking new jobs. An admitted job can finish. |
| **Drain** | Finish the current job and stay in the draining state until resumed. |
| **Resume** | Allow new work when the runtime is healthy and both limits are positive. |
| **Edit limits** | Set both logical CPUs (fractions allowed) and whole MiB. A job that no longer fits is preempted. Zero for either limit blocks new jobs. |
| **Execution profiles** | Restrict or restore new assignments within the locally approved set. |
| **Stop all** | After confirmation, pause and reclaim this worker's workloads. Interrupted jobs can retry under their existing retry policy. |

**Local choices take priority.** A local pause, drain or stop-all requires
`mesh-service resume` on the device. Dashboard changes can lower or restore
the contribution up to the locally authorized limits and physical capacity.
Use `mesh-service resources --cpu 2 --memory 2048` locally to set both the
current contribution and its maximum to 2 vCPU and 2048 MiB. For a foreground
worker use `mesh-worker` in place of `mesh-service`. Changes survive restarts.

The device panel shows the most recent request and when it was made.
**Waiting for worker** means the controller accepted it. **Awaiting
confirmation** means the controller sent it in a heartbeat response.
**Applied** means the worker confirmed the action. For stop-all this
includes local cleanup. The controller releases reservations separately
through attempt reporting or lease expiry.

If settings change during a request, refresh and check the device before
trying again. An expired request was never sent. An unconfirmed request
may have taken effect. Check the device locally after a failure or an
uncertain result. For immediate reclamation, run `mesh-service stop-all`
on the device, even if the controller is offline.

### Execution profiles

**Standard containers** have lower execution overhead and are intended for
trusted workloads. **Sandboxed containers** add isolation through gVisor,
with potentially higher resource usage. Only standard is authorized by
default, including after an upgrade. Both require non-sensitive workloads.

Use the worker's existing ID and state directory. Each local command replaces
the authorization set and clears earlier dashboard restrictions. Pick one.

| New work to accept | Local command |
| --- | --- |
| Standard only | `mesh-worker profiles --allow standard` |
| Sandboxed only | `mesh-worker profiles --allow sandboxed` |
| Both | `mesh-worker profiles --allow standard sandboxed` |
| Neither | `mesh-worker profiles --none` |

Use `mesh-service` instead of `mesh-worker` for an installed service. Settings
survive restart in the protected provider file inside Linux. `status` shows
the local ceiling, remote restriction and resulting permissions. These
commands work offline. Enabling sandbox permission alone cannot make it
available. Follow the [gVisor check](architecture/operations.md#optional-gvisor)
to verify the Linux environment separately.

In device details, check **Rootless**, **Available profiles**, **Enabled profiles**
and **gVisor**. Each switch shows confirmed eligibility, with a reason when
unavailable. A disabled switch can also mean the local provider has withheld
permission. Remote requests can narrow or restore locally authorized profiles.
While a request is pending or sent, the existing selection stays visible.
Wait for **Applied** and the updated heartbeat. If no profile is effective,
the device can stay healthy and connected without taking work.

Removing permission before launch preempts the assignment. An already
running job continues until completion, timeout or an existing interruption
such as stop-all. To reclaim resources immediately use `mesh-worker stop-all`.

### Manage credentials

1. Choose **Enroll device** and **Create token**. Copy the token before
   closing the dialog. Within ten minutes, paste it at the hidden prompt
   during [installation](installers.md#install-and-enroll) or
   [linking](#link-a-pre-existing-worker). Only the device stores its worker
   credential. You can close the dialog after copying.
2. Open **Credentials** to check pending token IDs and expiry times or cancel
   an unused token. If the response is lost, check the inventory and pending
   list before issuing another token. The secret cannot be retrieved again.
3. To retire a device, verify its UUID before choosing **Revoke** and confirming.
   Read [revocation behavior](#revoke-a-worker) first. Revocation is permanent.
4. **Change password** requires the current password and ends all provider
   sessions, including API sessions. Devices and unused enrollment tokens
   remain valid. Review them separately if you suspect unauthorized access.

## Create an account

Choose a username of 3–64 ASCII letters, digits, underscores, dots or hyphens,
starting with a letter or digit. Usernames are case insensitive. Choose a unique
password of 15–256 characters. There is no password reset flow yet.

```bash
mesh-service provider register --username alice --controller-url http://127.0.0.1:8000
mesh-service provider devices --username alice --controller-url http://127.0.0.1:8000
```

Each management command prompts for the password, uses a temporary session and
logs out at the end. No running local worker is required. The first device list
is empty. API clients can reuse a session for up to 12 hours. Logging out
leaves existing devices and unexpired enrollment tokens intact.

## Enroll a new device

On a trusted terminal request one grant per device.

```bash
mesh-service provider enrollment --username alice --controller-url http://127.0.0.1:8000
```

The response contains the grant ID, expiry and a **one-time token**. Keep the
token out of chat, command arguments, screenshots and logs. Transfer it privately
to the intended device. Never use someone else's grant unless you intend to
give their account control of that device identity.

Within ten minutes run the following command on a prepared Linux device, or
use the [macOS or Windows examples](installers.md#install-and-enroll). Supply
the token at the hidden prompt. The target controller must be the one that
issued the grant.

```bash
mesh-service install --enroll linux-01 --controller-url http://127.0.0.1:8000 \
  --engine podman --cpu 1 --memory 512
mesh-service status
```

For unattended installation a secret manager can supply
`MESHCOMPUTE_ENROLLMENT_TOKEN` to that process. The launcher removes the
variable before invoking the runtime. Only the resulting worker credential
goes into its OS credential store. Enrollment starts the background worker.
Use `provider devices` to check the UUID, heartbeat, effective state, engine
capabilities, contribution and reservations.

If an enrollment response is lost, check the device list and outstanding
grants before trying again. The command never automatically repeats registration.
Revoke an unreachable newly created identity before requesting another grant.

```bash
mesh-service provider pending --username alice --controller-url http://127.0.0.1:8000
mesh-service provider cancel --id ENROLLMENT_UUID --username alice --controller-url http://127.0.0.1:8000
```

Cancellation invalidates an unused grant. A consumed grant disappears from the
pending list. Check the device inventory if cancellation returns HTTP 404.

## Link a pre-existing worker

Generate a fresh grant, then run `mesh-service link` on the installed device.
It uses the stored worker credential and prompts for the grant. If the Linux
guest uses a different route, pass `--registration-url` with the trusted host
URL of the **same** controller. The launcher sends both credentials there.

Linking preserves the UUID, worker credential, reservations, limits and
participation state. For a foreground worker, see the
[link API](api.md#provider-accounts-and-enrollment). A linked identity cannot
be reassigned to another account.

## Revoke a worker

For planned retirement use `mesh-service stop-all` first. For a lost or
untrusted device revoke immediately from another trusted host.

```bash
mesh-service provider devices --username alice --controller-url http://127.0.0.1:8000
mesh-service provider revoke --id WORKER_UUID --username alice --controller-url http://127.0.0.1:8000
```

The device remains in inventory as `REVOKED`. Its credential is permanently
invalid, including on copied installations. The agent shuts down when it sees
the rejection. The background service stays stopped after a permanent rejection.
The controller cannot force an offline machine to stop. Outstanding assignments
remain reserved until lease expiry, then normal recovery decides whether to retry.

On a reachable machine local `status`, `stop-all` and `uninstall` remain
available. Verify cleanup before uninstalling. Uninstall removes the local
secret only. To contribute again, enroll a new UUID with a fresh grant.
