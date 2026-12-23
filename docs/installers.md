# Worker installers and background services

The unsigned development packages install the `mesh-service` launcher. The
provider chooses a controller, guest and CPU/memory contribution before any
worker starts. One background worker is supported per OS user.

| Host | Package | Starts at user login | Bearer storage |
| --- | --- | --- | --- |
| Debian-based Linux | `.deb` | systemd user unit | User-scoped systemd credentials or Secret Service |
| macOS | `.pkg` | launchd LaunchAgent | Login Keychain |
| Windows | `.exe` | Task Scheduler under the interactive WSL owner | Current-user DPAPI |

These packages require Python 3.12+ and an existing supported container engine.
The first enrollment and each upgrade need package index access in Linux.
macOS and Windows also need Python 3.12+ with venv in the selected Linux guest.
See [guest prerequisites and networking](development.md#phase-11-worker-hosts).
Use a trusted package source. Signing, notarization and automatic updates
are still pending. Windows service and WSL2 execution need live validation.

## Install and enroll

Use the provider's own OS login for every `mesh-service` command. First
[create a provider account and request a single-use token](providers.md).
The examples prompt for the token and start a new device immediately.
The launcher uses HTTPS for enrollment outside loopback. The selected guest
must be able to reach the same trusted controller.

To install an existing identity, replace `--enroll NAME` with `--id UUID`
and enter the bearer token at the hidden prompt. Non-interactive enrollment can
read `MESHCOMPUTE_WORKER_TOKEN`. Clear it from your shell after use. Stop any
foreground agent using this identity first. Retain the same worker ID, engine,
guest user and provider state directory. Stored provider limits take precedence
over initial values, including when the first command for an identity was
`status`. Use `mesh-service resources` to change them. To associate a previously
unowned installation with an account run `mesh-service link`. Legacy
`--register NAME` creates unowned workers only on opted-in lab controllers.

### Linux

Install Python with venv, systemd and a usable rootless Podman or Docker API.
For credential storage use systemd-creds 256+ with user-scoped encryption or,
on older desktops, install `libsecret-tools` and unlock the login collection.
Check that the selected engine socket is available at login.

```bash
sudo apt install ./dist/meshcompute-worker_0.1.0_all.deb
mesh-service install --enroll linux-worker --controller-url http://127.0.0.1:8000 \
  --engine podman --cpu 1 --memory 512
mesh-service status
```

Other Linux distributions with the same prerequisites can run the portable
launcher with `python3 -I dist/mesh-service.pyz` in place of `mesh-service`.
The unit is `meshcompute-worker.service`. Inspect it with
`systemctl --user status meshcompute-worker.service` and
`journalctl --user -u meshcompute-worker.service`. The service uses
`~/.local/share/meshcompute-service` and a dedicated Python environment.

### macOS

Install `MeshCompute-0.1.0.pkg` using Installer. Ensure `python3` on your PATH
is 3.12 or newer and check `podman machine list`. This example registers against
a controller on the Mac. The guest connects through its own route to the host.

```bash
/usr/local/bin/mesh-service install --machine meshcompute-validation --start-machine \
  --enroll mac-worker --registration-url http://127.0.0.1:8000 \
  --controller-url http://host.containers.internal:8000 --cpu 1 --memory 512
/usr/local/bin/mesh-service status
```

Substitute your machine name. The optional `--start-machine` permits the launcher
to start that existing machine when needed at enrollment, upgrade and login.
Otherwise start it yourself. No command creates, deletes or stops a VM.
Inspect the LaunchAgent with
`launchctl print "gui/$(id -u)/org.meshcompute.worker"`. The log is
`~/Library/Application Support/MeshCompute/Service/worker.log`.

### Windows

Run `MeshCompute-0.1.0.exe` as the user who owns the distribution. Install
Python with the `py` launcher and `pythonw.exe`. Check the VERSION column in
`wsl.exe --list --verbose`. Use PowerShell with a trusted URL reachable
from both Windows and the guest, or add `--registration-url` for a separate
route to the same controller.

```powershell
$service = "$env:LOCALAPPDATA\Programs\MeshCompute\mesh-service.cmd"
& $service install --distro Ubuntu-24.04 --enroll windows-worker --controller-url https://controller.example.org --engine podman --cpu 1 --memory 512
& $service status
```

The long-running login task is named `MeshCompute-Worker-<user SID>`.
It runs as the signed-in user because WSL distributions belong to that user.
Inspect the task in Task Scheduler and the log in
`%LOCALAPPDATA%\MeshCompute\Service\worker.log`. Use `& $service` in place of
`mesh-service` in the operations below.

## Operate and remove

| Command | Effect |
| --- | --- |
| `mesh-service doctor` | Probe the Linux engine and report its socket and architecture |
| `mesh-service status` | Show service, provider and active attempt state |
| `mesh-service pause`, `drain`, `resume` | Change participation through the existing local controls |
| `mesh-service resources --cpu 2 --memory 2048` | Set CPU and memory in MiB, preempting excess work when needed |
| `mesh-service stop-all` | Reclaim owned workloads and leave participation paused |
| `mesh-service stop` | Shut down the agent and disable login startup |
| `mesh-service start` or `restart` | Enable login startup and start the agent with existing participation settings |
| `mesh-service upgrade` | Apply an updated package and refresh the Linux runtime, preserving identity, settings and stopped state |
| `mesh-service uninstall` | Stop and unregister the service and remove its credential, private launcher and logs |

Use `stop-all` to confirm local reclamation before retiring a machine. Provider
commands require the local engine or guest as appropriate and work through a
controller outage. The background launcher stores only nonsecret settings in
`settings.json`. Optional `MESHCOMPUTE_WORKER_STATE_DIR`, `PODMAN_SOCKET` and
`DOCKER_SOCKET` overrides use the full `MESHCOMPUTE_WORKER_` prefix and absolute
Linux paths. Set these at enrollment. Each desktop guest shares its Phase 11
worker installation, so stop other agents using it before installation or upgrade.

Install a newer native package before running `mesh-service upgrade`. Keep the
Python installation used for the service available. After a failed start, check
the engine and service logs, then use `start` to retry the saved enrollment.
If setup failed before enrollment, fix the prerequisites and retry `install`
or run `mesh-service uninstall` to clear the partial installation. A new
registration creates a new identity.

Run `mesh-service uninstall` for each enrolled user before removing the package.
The Linux package can then be removed with `sudo apt remove meshcompute-worker`.
On Windows use Installed Apps. On macOS remove the launcher and package receipt
after verifying the installed paths with `pkgutil --files org.meshcompute.worker`.

```bash
sudo rm /usr/local/bin/mesh-service /usr/local/lib/meshcompute/mesh-service.pyz
sudo rmdir /usr/local/lib/meshcompute
sudo pkgutil --forget org.meshcompute.worker
```

Local uninstall preserves the shared guest runtime, Linux provider settings,
container engines and controller history. [Revoke the device](providers.md#revoke-a-worker)
to invalidate separately saved copies of the worker credential.

## Build and verify

From the repository root, run the appropriate build command. Outputs go to
the ignored `dist/` directory. The launcher contains the worker and common
sources, with no checkout, lab database, credentials or virtual environment.

| Command | Build requirement |
| --- | --- |
| `python3 installers/build.py linux` | dpkg-deb |
| `python3 installers/build.py macos` | macOS pkgbuild |
| `python3 installers/build.py windows` | NSIS 3 with makensis on PATH |
| `python3 installers/build.py portable` | Python 3.12+ |

Run `python -m unittest local_test.test_service` for service tests. CI also builds
the packages and retains unsigned artifacts on pushes. To verify a real login
service, use an isolated controller, a fresh OS profile and the
[desktop job checks](development.md#verify-a-desktop-worker). Confirm a healthy
heartbeat, pause and restart, verify pause persists, resume, then stop during a
sleep job. Check for local cleanup, a PREEMPTED attempt and a released reservation.
Upgrade while stopped and verify the service stays stopped. Start again, test
offline stop-all, uninstall and check that the service entry and local credential
are gone.
