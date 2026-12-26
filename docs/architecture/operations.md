# MeshCompute Operations Runbook

The companion PDF records the Phase 8 snapshot. This guide covers remote controls and Phase 16 execution profiles.

## 1. Operating scope

For current account and device operations see [provider enrollment and
revocation](../providers.md). The foreground registration examples below use
the unowned development lab mode enabled by `make dev-up`.

This runbook covers the Linux local lab with a FastAPI controller, PostgreSQL in Podman or Docker Compose, and Linux worker processes.

Run commands from the MeshCompute repository root. Examples use `podman-compose`; if your working setup uses the Compose plugin, use `COMPOSE='podman compose'`. Docker users can use `COMPOSE='docker compose'`, with the Docker-specific engine and image targets. Do not mix engines accidentally: their image stores can differ.

## 2. Start the local environment

### First-time Python setup

Requires Linux, Python 3.12+, an installed Compose implementation, and a usable local container engine.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
# Create local controller configuration only if it does not exist.
test -f .env || cp .env.example .env
```

`.env` configures the controller; workers use process environment variables and do not load that file. `MESHCOMPUTE_DATABASE_URL` can override the default database connection.

### Podman readiness

```bash
systemctl --user enable --now podman.socket
systemctl --user status podman.socket --no-pager
make check-engines
```

Socket enablement is a one-time host setup action; it is unnecessary if already configured. The default worker socket is `$XDG_RUNTIME_DIR/podman/podman.sock`, falling back to `/run/user/<uid>/podman/podman.sock`. `make check-engines` diagnoses API usability; a successful probe alone does not prove workload cgroup restrictions can be enforced.

### Start and verify

In Terminal A, with the virtual environment active:

```bash
make dev-up COMPOSE=podman-compose
```

This starts PostgreSQL, waits for it, applies Alembic migrations, and runs the controller in the foreground at `127.0.0.1:8000`. Ctrl-C stops the controller; the database remains running.

In Terminal B:

```bash
source .venv/bin/activate
curl --fail http://127.0.0.1:8000/health
make dev-status
make dev-state
alembic current
alembic check
```

Check that health returns `{"status":"ok"}` and verify the migration head
`0009` separately. Health checks database connectivity only. Use
`http://127.0.0.1:8000/docs` for API inspection.

### Build example images explicitly

```bash
make examples-check
make examples-build-podman
```

The examples cover success, failure, sleep, CPU burn, memory hold, Monte Carlo, and a rejected-volume fixture used by execution checks. Test suites do not silently install engines or build images. For Docker use `make examples-build-docker`.

## 3. Register and configure a worker

Each registration creates a new worker identity. Names are not unique identities. Capture credentials in memory and do not enable shell tracing (`set -x`).

```bash
export MESHCOMPUTE_WORKER_CONTROLLER_URL=http://127.0.0.1:8000
registration=$(curl --fail --silent --show-error \
  "$MESHCOMPUTE_WORKER_CONTROLLER_URL/v1/workers/register" \
  -H 'Content-Type: application/json' \
  -d '{"name":"local-provider","agent_version":"0.1.0"}')
export MESHCOMPUTE_WORKER_ID=$(printf '%s' "$registration" | \
  python -c 'import json,sys; print(json.load(sys.stdin)["id"])')
export MESHCOMPUTE_WORKER_TOKEN=$(printf '%s' "$registration" | \
  python -c 'import json,sys; print(json.load(sys.stdin)["token"])')
unset registration
export MESHCOMPUTE_WORKER_CONTAINER_ENGINE=podman
export MESHCOMPUTE_WORKER_CPU_LIMIT=1
export MESHCOMPUTE_WORKER_MEMORY_LIMIT_MB=256
mesh-worker status
```

The token is returned only on registration; the controller stores its hash. The production worker does not persist it. Losing the token currently requires registering a new identity. Before abandoning an old identity, inspect its reservations and labeled containers; a new identity does not automatically clean up the old one's workloads.

| Configuration suffix | Default or use |
| --- | --- |
| `CONTROLLER_URL` | `http://127.0.0.1:8000` |
| `ID`, `TOKEN` | Required UUID and token for agent operations; local controls need the ID but no token |
| `CONTAINER_ENGINE` | `auto` prefers verified rootless Podman and allows Docker fallback. Use `podman` to require rootless Podman or `docker` to require Docker. |
| `CPU_LIMIT`, `MEMORY_LIMIT_MB` | Initial contribution; defaults are zero; memory is MiB |
| `STATE_DIR` | `$XDG_STATE_HOME/meshcompute` or `~/.local/state/meshcompute` |
| `PODMAN_SOCKET`, `DOCKER_SOCKET` | Local engine socket overrides; Docker defaults to `/var/run/docker.sock` |
| `POLL_INTERVAL_SECONDS`, `MAX_POLL_BACKOFF_SECONDS` | `run` idle polling interval and retry cap. Defaults are 2 and 30 seconds |

All suffixes use the prefix `MESHCOMPUTE_WORKER_`. Stored provider settings take precedence over initial environment contribution values after first use. To change existing settings, use `mesh-worker resources`, not just a new export. Limits above physical capacity are capped when advertised.

## 4. Submit and execute one job

Use Terminal B, retaining the worker environment from registration. The example image must exist in the selected engine's store.

```bash
curl --fail --silent --show-error \
  http://127.0.0.1:8000/v1/jobs \
  -H 'Content-Type: application/json' \
  -d '{
    "name":"architecture-smoke",
    "runtime":"container",
    "image":"localhost/meshcompute-success:dev",
    "command":["python","/app/main.py"],
    "resources":{"cpu":0.5,"memory_mb":128},
    "timeout_seconds":30,
    "max_attempts":2
  }'
mesh-worker work-once
```

Keep the returned job UUID and the attempt UUID printed by the worker. `work-once` performs startup reconciliation, starts its own heartbeats, claims once, renews its lease during preparation/execution, cleans up, reports, and exits. A separate heartbeat process for that identity is unnecessary.

The scheduler chooses the oldest compatible fitting queued job, so this invocation may execute an earlier job if the queue was already populated. Inspect `make dev-state` first if you need an isolated smoke check. If you choose a different image, use its correct executable path rather than assuming `/app/main.py`.

```bash
make dev-state
job_id=REPLACE_WITH_RETURNED_JOB_UUID
attempt_id=REPLACE_WITH_PRINTED_ATTEMPT_UUID
curl --fail "http://127.0.0.1:8000/v1/jobs/$job_id"
curl --fail "http://127.0.0.1:8000/v1/attempts/$attempt_id"
```

Success means job and attempt are `SUCCEEDED`, exit code is 0, output is inspectable, and the controller allocation is released. A workload exit alone is not sufficient: confirm the controller recorded its result.

| Command | What it actually does |
| --- | --- |
| `mesh-worker` | Heartbeats and reconciliation; no automatic claims or execution |
| `mesh-worker claim` | Diagnostic reservation only; starts no container and does not renew |
| `mesh-worker work-once` | At most one real execution; exits after result or error |
| `mesh-worker run` | Heartbeat and continuously claim and execute one workload at a time |
| `mesh-worker reconcile` | One reconciliation pass; reports whether active work still blocks claims |

A diagnostic claim normally expires after 30 seconds and becomes `LOST`; it consumes an attempt and may requeue the job. Avoid using it as a harmless queue-inspection command.

## 5. Provider controls and cancellation

For enrolled continuous workers, open a device in the
[provider dashboard](../providers.md#remote-controls). Check the worker's
confirmation before relying on a change. Use local commands to release
a local hold, raise the contribution ceiling or reclaim work immediately.

Use the same worker ID, local user, engine configuration and state directory as the agent. Local controls work without the worker bearer token.

```bash
mesh-worker status
mesh-worker pause
mesh-worker drain
mesh-worker resources --cpu 1 --memory 256
mesh-worker stop-all
mesh-worker resume
```

These are independent actions, not a sequence to run blindly. Choose the action you need.

| Action | Expected effect |
| --- | --- |
| `pause` | Stop new local claims; existing execution continues |
| `drain` | Stop new local claims and let active work finish; participation remains draining until changed |
| `resources` | Persist new contribution and advertise it; requires both CPU and integer MiB memory |
| `stop-all` | Pause, reclaim live work and explicitly worker-labeled leftovers; wait for local cleanup confirmation |
| `resume` | Permit new work if runtime health and capacity allow |

In `run`, lowering CPU or memory below the active attempt's requirements preempts it. `stop-all` reclaims workloads for the selected worker identity and requires an explicit resume. If it fails, inspect the engine before resuming.

For requester cancellation of a queued job:

```bash
curl --fail -X POST \
  "http://127.0.0.1:8000/v1/jobs/$job_id/cancel"
```

This returns 409 once the job is assigned/running. There is no current local `cancel <attempt-id>` command. Provider preemption can requeue a job; requester cancellation ends requester interest, so the two operations are not interchangeable.

## 6. Inspect controller state and PostgreSQL

Prefer the API and `make dev-state` for routine diagnosis. SQL is useful when comparing persistent state, allocations and leases. In the default Podman Compose lab:

```bash
podman-compose exec postgres psql -U meshcompute -d meshcompute
```

Useful psql inspection:

```sql
\dt
\d jobs
\d job_attempts
\d worker_allocations
BEGIN READ ONLY;
SELECT id, name, state, last_heartbeat FROM workers;
SELECT id, name, state, max_attempts FROM jobs;
SELECT id, job_id, worker_id, attempt_number, state,
       lease_expires_at, failure_reason
FROM job_attempts ORDER BY created_at DESC LIMIT 20;
SELECT worker_id, SUM(cpu_reserved) AS cpu_reserved,
       SUM(memory_reserved_mb) AS memory_reserved_mb
FROM worker_allocations GROUP BY worker_id;
ROLLBACK;
\q
```

SQL `workers.state` is the last reported state. The API derives effective health from heartbeat age, so a database row can say `HEALTHY` while the API correctly says `OFFLINE`. Do not select or share token hashes unnecessarily, and do not repair reservations by manually deleting allocation rows: that can disagree with real execution.

Optional desktop database clients can connect to `127.0.0.1:5432`, database/user/password `meshcompute` in the unchanged local Compose configuration. These are development-only defaults.

For engine inspection:

```bash
podman ps -a --filter label=io.meshcompute.attempt
podman ps -a \
  --filter "label=io.meshcompute.worker=$MESHCOMPUTE_WORKER_ID"
```

Read output tails from the attempt API. Engine logging is deliberately disabled for workloads, so `podman logs` is not the authoritative MeshCompute result store. Tails are limited to 64 KiB per stream and can be truncated.

## 7. Incident playbook

### A job remains queued or work-once reports no work

Inspect `make dev-state`, `mesh-worker status`, and `/v1/workers`. Confirm fresh effective `HEALTHY` state, nonzero stored contribution, runtime availability, enough CPU/memory after reservations, and no local pause/drain. `REGISTERING` means no successful heartbeat. Staleness becomes degraded at 15 seconds and offline after 30.

Run `make check-engines` for runtime problems and `mesh-worker reconcile` for unresolved prior work. A failed startup comparison prevents heartbeats from starting; a successful comparison with existing work can allow heartbeats but still block claims. Do not repeatedly issue diagnostic claims to fix a queue.

### Claim response was lost or invalid

The assignment may have committed. `run` backs off and reconciles before another claim. If you issued a manual claim, inspect jobs, attempts and allocations before trying again. An abandoned lease expires and is recovered normally.

### Container execution fails

Inspect the attempt's `failure_reason`, engine and output tails. `IMAGE_PULL_FAILED` suggests an unavailable image or registry path; verify the image exists in the chosen engine. `SECURITY_POLICY_UNSUPPORTED` means policy verification rejected the runtime/image/resources; do not weaken restrictions to force success. Image-declared volumes are rejected. CPU requests below the executor's supported quota minimum (0.01 CPU) or unsupported precision can also be rejected after scheduling.

`NONZERO_EXIT` is a workload error; `TIMEOUT` exceeded the execution deadline. Image preparation has a separate bounded pull deadline. Ordinary failure and timeout do not automatically retry, even if `max_attempts` is larger than one.

### Worker crashes or loses controller connectivity

Keep PostgreSQL and the controller available if possible. Lease renewal loss makes a surviving agent stop local execution; a hard kill may leave an orphan container. After lease expiry, controller recovery marks the attempt lost, releases its reservation and requeues while attempts remain. Recovery runs about every five seconds, but database outages/locks and backlog can delay it.

Restart using the same worker identity/configuration, then reconcile. Valid surviving work is not adopted; it blocks claims until resolved. If the provider needs resources immediately, `mesh-worker stop-all` works locally without waiting for the controller. Verify both local container removal and eventual controller release.

### Missing workload or leftover container

Run `mesh-worker reconcile`. A successfully scanned missing running workload can become `LOST / WORKLOAD_MISSING`. Unreachable engines are not evidence of absence. Reconciliation preserves unrelated containers and persistent volumes, and leaves unattributable legacy containers for manual inspection. A container name by itself is not sufficient ownership evidence.

### Result reporting or cleanup is unresolved

Do not assume capacity was released or launch the same attempt again. Inspect the attempt API, allocation ledger and labeled engine objects. Cleanup failures can leave a workload present; a reporting failure can leave a committed terminal result or an active lease. Once ownership and runtime connectivity are restored, reconcile and let normal result/recovery paths update state. Conflicting terminal reports are rejected rather than overwriting history.

### Authentication or protocol rejection

Check controller URL, worker UUID and token pairing. 401 indicates invalid worker credentials; 403 can indicate another worker's attempt; 409 indicates state/lease conflict. Permanent authentication/protocol errors stop the agent rather than retry forever. Never paste tokens into shared logs. If credentials are lost, inspect and retire the old identity's work before registering a replacement.

### Controller or database unavailable

Check the foreground controller terminal and database status with `podman-compose ps` and `podman-compose logs --tail=100 postgres`. Restore database availability and required schema, then restart the controller. Persisted leases survive restart and recovery resumes. Existing workers may already have stopped due to lease loss, so expect lost attempts and possible retries; do not infer successful execution from old `RUNNING` rows.

## 8. Validation commands and safe test setup

| Target | What it verifies | Setup and effects |
| --- | --- | --- |
| `make test-local-runtime` | Engine, example runs and cgroup restrictions | Podman and prebuilt images; no scheduler proof |
| `make test-local-assignment` | Real-worker advertisement and controller assignment | Controller plus separate `make dev-real-worker`; assignment is not execution |
| `make test-local` | Runtime then assignment checks | Aggregate of the preceding two only |
| `make test-execution` | Real controller-to-worker execution, results and failure paths | Normal controller running; no separate heartbeat agent needed |
| `make test-recovery` | Lease renewal/expiry, restart, stale results and retries | Owns temporary controller; stop normal controller/agents first |
| `make test-provider` | Local controls, offline reclaim and preemption | Owns temporary controller; needs idle migrated database |
| `make test-reconciliation` | Orphan/missing-work reconciliation and ownership safety | Owns temporary controller; needs idle migrated database |
| `make test-continuous` | Two workers, idle polling, controller outage, provider controls and hard-death recovery | Owns temporary controller; needs idle migrated database and built examples |
| `make test-scheduler` | Scheduling/accounting/concurrency scenarios | Explicit destructive local reset confirmation; disposable lab only |

`make test-local` is not the full suite. For the recovery/provider/reconciliation group, stop the normal controller and workers, leave PostgreSQL running, apply migrations, build required images, and inspect state before running one suite at a time:

```bash
make dev-db-up COMPOSE=podman-compose
make dev-migrate
make dev-state
make test-recovery
make test-provider
make test-reconciliation
make dev-state
```

These suites refuse active queued/running work or unsafe setup and retain result history. Resolve the active work rather than bypassing guards. Scheduler reset tests are separate because they erase local fixture state. Lab helpers use protected credential files and a separate provider-state directory; manual production commands use environment credentials. Do not confuse those identities or directories.

This documentation task did not rerun these tests. Engine support in source and a historical successful lab run are distinct from validation on a newly configured machine.

## 9. Shutdown, backup and restart

For graceful shutdown, drain each executing worker and let its one-shot job finish. If immediate local reclamation is required, stop-all each identity and confirm cleanup. Stop heartbeat processes, stop the foreground controller, then stop the Compose stack:

```bash
make dev-down COMPOSE=podman-compose
unset MESHCOMPUTE_WORKER_TOKEN
```

Compose down preserves the named database volume. `down -v`, `make dev-reset`, and migration downgrades can destroy state; they are not routine shutdown or incident-repair actions. A stopped database is not a backup.

Before intentional destructive lab work, an operator can take a logical backup while PostgreSQL is available:

```bash
mkdir -p backups
chmod 700 backups
umask 077
backup_file="backups/meshcompute-$(date +%Y%m%d-%H%M%S).dump"
podman-compose exec -T postgres \
  pg_dump -U meshcompute -d meshcompute -Fc > "$backup_file"
test -s "$backup_file"
```

This is an operator procedure, not a repository-managed backup service. Check the dump command's exit status; nonempty output alone is insufficient verification. Protect the dump: it contains workload history, outputs and worker token hashes. Restore-test into a separate disposable database before relying on it. Restoring an old snapshot into an active controller can replay stale assignments, so recovery requires workers to be stopped, schema/version compatibility checked, and reconciliation before claims resume.

Restart with `make dev-up`, confirm database/schema health, restore the intended worker environment, inspect controller state and reconcile before running new work. Preserve the existing database volume and provider settings.

## 10. Current deployment boundary and references

This revision is suited to a trusted lab. The provider dashboard requires a session. Requester submission, inspection, cancellation and Prometheus metrics remain open to clients with controller access. Installers are unsigned development builds.

Before a cloud pilot, decide how to restrict controller access and authenticate requesters, terminate TLS, protect PostgreSQL, store/rotate credentials, back up and restore state, supervise services, collect logs/metrics, and manage image/disk growth. This is proposed operational work, not existing functionality. Keep the worker's outbound-only connection model and local resource authority intact.

Source baseline: [MeshCompute at f77645a](https://github.com/hwrigh4/MeshCompute/tree/f77645a5bc2ea6b5e456bd1b8bd99957db30d4a4). Command definitions: `Makefile` and `worker/main.py`. Detailed lab instructions: `local_test/README.md` and `docs/development.md`. Runtime/configuration: `worker/config.py`, `worker/agent/`, `worker/preemption/control.py`, `worker/executors/`. Controller behavior: `controller/api/` and `controller/services/`.

Maintain this runbook alongside changes to commands, credentials, configuration, migrations, recovery behavior and test prerequisites. Consult the Architecture Guide for state and ownership invariants before changing operational procedures.

## Optional gVisor

### Upgrade and compatibility

Stop older controllers before enabling sandbox submissions. Run
`.venv/bin/python -m alembic upgrade head` and `.venv/bin/python -m alembic check`.
Start the new controller first, then upgrade agents. Old agents stay
standard-only. An old scheduler would ignore profile requirements, so keep
the new controller and schema in place while sandbox jobs exist. Migration
`0009` refuses downgrade with sandbox history.

| Linux execution environment | Standard | Sandboxed |
| --- | --- | --- |
| Rootless Podman with crun or runc | Existing path | Experimental, requires the checks below |
| Docker Engine | Existing path | Disabled pending real validation |
| Rootful Podman or unknown Podman privilege mode | Ineligible | Ineligible |

The local validation guest ran standard crun and rejected a missing runsc.
No successful runsc execution has been verified for that guest. On macOS
and Windows use the selected Linux guest's own binaries, image store,
delegated cgroups and user socket. A host-side installation alone has no effect.

### Prepare the Linux environment

1. Use the provider account in the execution environment. Confirm
   `podman info --debug`, a rootless [Podman socket](https://docs.podman.io/en/latest/markdown/podman-system-service.1.html),
   working subordinate UID/GID mappings and delegated cgroup v2 CPU, memory,
   swap and PID controllers. Never share the socket with jobs.
2. If desired, manually follow the [official gVisor installation guide](https://gvisor.dev/docs/user_guide/install/)
   for the guest architecture. Verify the release and keep its matching
   `gvisor-bin` sidecars with the binary. Check `runsc --version`.
   Skip Docker registration. Use Podman's caller-configured user namespace
   as described by the [rootless guide](https://gvisor.dev/docs/user_guide/rootless/).
3. Check the engine's [named runtime configuration](https://github.com/containers/podman/blob/main/vendor/go.podman.io/common/pkg/config/containers.conf).
   If needed, add the actual trusted installation path to the provider's
   `~/.config/containers/containers.conf` under the existing table, or add
   the table once. Keep the regular default. Let the user API service
   reload its configuration when idle. MeshCompute performs no installation
   or configuration changes.

```toml
[engine.runtimes]
runsc = ["/usr/local/bin/runsc"]
```

4. Build the trusted diagnostic image locally from this checkout. Run the
   following on Linux with the existing worker ID, state directory and
   engine settings. Stop the execution loop first to avoid overlapping
   provider work. The explicit diagnostic consumes up to 0.5 CPU and
   256 MiB for a short local test independent of job permissions.

```bash
make examples-build-podman
make check-sandbox
mesh-worker refresh-profiles
mesh-worker profiles --allow standard sandboxed
mesh-worker status
mesh-worker run
```

For a managed worker, use `mesh-service stop`, `mesh-service refresh-profiles`,
`mesh-service profiles --allow standard sandboxed` and `mesh-service start`.
Build images in the selected guest before the refresh. The lab check uses
temporary state. The worker refresh persists evidence for this identity.
Both use the local success image, disable pulls, verify native runtime and
policy, check the host cgroup and exercise bounded output and removal.
The normal heartbeat performs read-only checks. Refresh again after a
guest reboot, runtime or engine update, configuration change or setup failure.

### Troubleshoot isolation

- **Missing runsc** means the configured engine has no usable executable
  entry. Some versions list a path even when the binary is absent.
- **Diagnostic failed** means native creation, runtime identity, restrictions,
  execution, host inspection, output or cleanup could not be confirmed.
  Check `journalctl --user -u podman.service`, local image availability and
  cgroup delegation. Host inspection requires a container-ID-specific group
  charging both `runsc-sandbox` and `runsc-gofer`. A different process layout
  or an unreadable host hierarchy fails closed. Check for labeled leftovers.
- Some rootless hosts cannot install gVisor's device filter. Leave sandboxing
  unavailable there. Never disable cgroups, device filtering, seccomp or
  networking restrictions, grant privileges or change the global default to
  make a test pass.
- **Healthy but idle** can mean no effective profiles or insufficient
  resources. Compare supported, permitted and enabled profiles on the
  dashboard. Re-enable standard only if the provider wants trusted work.
- Sandboxing primarily protects the provider. The provider can still read
  data and fabricate output. Use a trusted development network and non-sensitive
  workloads. A successful probe is local evidence, not security attestation.

### Profile metrics

Controller gauges `meshcompute_profile_jobs` and `meshcompute_profile_attempts`
count stored rows per requested profile. `meshcompute_sandbox_available_cpu`
and `meshcompute_sandbox_available_memory_bytes` sum fresh, healthy, unreserved
capacity with an effective sandbox profile and no outstanding control.
These resources overlap standard capacity on dual-profile machines. A
single-attempt worker can still be busy. Worker metrics include
`meshcompute_profile_execution_seconds` (launch to cleanup),
`meshcompute_runtime_detection_failures_total` (unavailable transitions)
and `meshcompute_sandbox_initialization_failures_total` (setup failures).
Counters are process-local. A separate refresh CLI exits after printing
diagnostics. Check its exit status directly. Structured logs include the
requested profile and verified runtime where known. Metrics use only bounded
profile and runtime values and exclude device IDs, paths and arbitrary errors.
