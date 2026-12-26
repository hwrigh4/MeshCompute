# Local functional tests

This repo-root Python package holds MeshCompute's local functional testing tools.
It keeps these kinds of validation distinct:

- **Simulated scheduler scenarios:** real PostgreSQL/API transactions with
  simulated worker hardware and capabilities. `make test-scheduler` explicitly
  resets the local lab; it is not part of `test-local`.
- **Real runtime checks:** Podman API detection, bounded example source checks,
  six sequential restricted containers, and configured cgroup v2 limits.
- **Real-worker assignment:** the production heartbeat agent and one explicit
  claim, verified against the database. This diagnostic stops at LEASED.
- **Real execution:** `make test-execution` runs the production one-shot worker,
  all six example workloads, and focused resource/security/output checks. Results
  become terminal and allocations are released; no recovery/requeue is simulated.

## Setup and main command

Use Linux, Python 3.12+, Make, the installed project dependencies, PostgreSQL 17,
and working Podman CLI/API access (rootless preferred). The workflow below also
needs `podman-compose`. Run from the repository root with `.venv` available;
see [development setup](../docs/development.md) for installation and API sockets.
This package is included in project packaging, but the lab requires a checkout
for `examples/` and migrations; use an editable install for development.

Build the six example images explicitly if missing:

```bash
make examples-build-podman
```

Use three terminals with matching local configuration:

```bash
# Terminal 1
make dev-up COMPOSE=podman-compose

# Terminal 2: once the controller is ready, leave the worker running
make dev-real-worker

# Terminal 3: wait for the worker's first HEALTHY heartbeat
make dev-state
make test-local
```

`test-local` runs these aggregates sequentially and stops on failure, even with
`make -j`:

| Command | Checks, in order |
| --- | --- |
| `make test-local-runtime` | Required Podman API probe; example sources; six restricted Podman runs; actual CPU/memory/PID cgroup limits |
| `make test-local-assignment` | Controller/database status; real-worker assignment |

Run one aggregate at a time. Aggregates never install software, build/pull images,
start persistent services, or reset state. The worker's default 1 CPU / 256 MiB
contribution configures scheduler capacity; the separate Podman runs validate
kernel limits (1 CPU / 128 MiB / 64 PIDs), not a stress test or isolation audit.

## Diagnosis, reruns, and shutdown

Individual commands remain available: `make check-engines`, `make examples-check`,
`make examples-run-podman`, `make check-container-limits`, `make dev-status`,
`make dev-state`, and `make test-real-worker`. For a required Podman-only probe:

```bash
.venv/bin/python -m local_test.engines --engine podman --require
```

Sources and Containerfiles remain in `examples/`. Saved credentials and locks
remain in the gitignored `.meshcompute-lab/`, with the same identities and file
format, directory mode 0700, and credential mode 0600. Saved identity formats remain compatible; see the Phase 6 database migration guard.
Tokens are never printed or passed as command arguments.

Assignment results stay in PostgreSQL for `make dev-state`. A rerun requires a
clean lab. Diagnostic claims do not renew: Phase 6 expires their leases and
releases reservations automatically. Stopping a worker **does not itself release
reservations**. Inspect state after recovery. The diagnostic helper still
requires empty attempt history, unlike execution/recovery suites. After inspecting results, stop agents
with Ctrl-C and run `make dev-reset` only if all existing local lab data can be
deleted; then restart `make dev-real-worker`, wait for HEALTHY, and retest.
Never blindly retry an ambiguous claim: inspect persisted state first.

For shutdown, Ctrl-C the worker and controller in their terminals, then optionally
run `make dev-down COMPOSE=podman-compose` to stop PostgreSQL and retain its volume.

On one Crostini Chromebook, a Netavark nftables failure was resolved with:

```bash
NETAVARK_FW=iptables make dev-up COMPOSE=podman-compose
```

This is an optional per-command workaround, not a universal fix or global default.

These tests target a localhost controller and database. Future remote functional
tests need explicit configuration and separate safeguards; do not weaken the
local guards. See [development.md](../docs/development.md) for full lifecycle,
restrictions, engine overrides, and explicit scheduler reset scenarios.


## Phase 5 end-to-end execution

Keep Terminal 1's controller/database running. Stop Terminal 2's heartbeat agent;
Phase 5 work-once maintains its own heartbeat. With the example images built:

```bash
make dev-state
make test-execution
make dev-state
```

The helper defaults to `auto` (Podman preferred, Docker fallback). Use
`.venv/bin/python -m local_test.execution --engine podman --scenario success`
for one check, or `--engine docker` for Docker. It refuses queued/running work and
reservations, builds/pulls nothing, and never resets data. Existing terminal
history is compatible with reruns. Diagnostic reservations now expire; inspect
state before rerunning. Old unleased reservations require inspection before migration.

`make dev-work-once` executes one manually submitted job using the protected real
identity. Production `mesh-worker work-once` takes credentials only through the
environment, sends heartbeats, claims once, executes, reports, and exits. No
separate heartbeat process is required. Only LOST/PREEMPTED attempts retry up to `max_attempts`;
ordinary execution failures remain terminal.
Inspect the printed attempt through `GET /v1/attempts/{id}` or `make dev-state`.
See the [execution workflow and limits](../docs/development.md#phase-5-container-execution)
for security policy, output limits, failure handling, migrations, and shutdown.


Phase 5.1 adds exactly four scenarios to the same `make test-execution` suite:
`image-failure`, `policy-rejection`, `oversized-result`, and `name-collision`.
Run one with `python -m local_test.execution --scenario NAME`. Build the tiny
rejected-volume fixture first with
`python -m local_test.examples build --engine podman --name test-volume`
(or use the normal full image-build command). The original six source/runtime
checks remain unchanged.

These prove real-engine acquisition failure and fail-closed policy rejection,
HTTP 413 with unchanged assigned state, and preservation of an unrelated-name
fixture. No controller result is fabricated: reservations are released by normal
worker terminal reporting. The oversized-request check subsequently executes its
success job; the collision fixture is removed only after preservation is proven.
See [scenario details](../docs/development.md#phase-51-failure-path-checks) for
expected states, real-engine versus fixture behavior, and cleanup.


## Phase 6 recovery

`make test-recovery` tests leases against real PostgreSQL and a real engine. Stop
other controllers/agents for the lab first: this helper owns a temporary
controller so it can test restart safely, and refuses an occupied port. It never
resets data, installs software, or builds images.

```bash
make dev-db-up COMPOSE=podman-compose
make dev-migrate
make dev-state
make test-recovery
make dev-state
```

Build success/sleep images explicitly if missing. `--engine podman` or `--engine
docker` on `python -m local_test.recovery` requires that engine. Checks cover a
40-second renewed workload, expired diagnostic claim with fresh heartbeat,
SIGKILL and retry on a second worker, exhausted attempts, stale/authenticated
requests, competing recovery transactions, terminal replay, controller restart,
and local termination after connectivity loss. SQL backdating and direct API
fixtures are labeled separately from real-engine behavior. Results stay in the
DB; protected recovery identities stay in `.meshcompute-lab/recovery-workers.json`.

Heartbeats do not renew leases. Leases last 30 seconds, renew every 10, and are
recovered by the controller about every 5. Only LOST/PREEMPTED attempts requeue while
attempts remain. Stale workers cannot mutate expired assignments. Hard death can
leave an orphan provider container and overlapping retry execution: this is
at-least-once behavior. The harness cleans only its labeled orphan fixtures;
Phase 8 production reconciliation cleans stale owned containers after restart/reconnect. See
[recovery details](../docs/development.md#phase-6-leases-and-failure-recovery).


## Phase 7 provider controls

`make test-provider` reuses the owned-controller recovery harness. Stop normal
controllers/agents first, start PostgreSQL, migrate, and build success/sleep images
explicitly if missing. The suite refuses active work and never resets data.

It validates real pause/resume, settings across restart, draining, capacity
reduction without killing work, online/offline stop-all, PREEMPTED retries and
exhaustion, and preservation of an unrelated restricted container. Only the
ownership check briefly overlaps two small workloads. Test fixtures and retained
results follow the existing local lab conventions. Use `--engine podman` or
`--engine docker` through `python -m local_test.provider` for diagnosis.

For manual controls use `mesh-worker status|pause|resume|drain|stop-all` and
`mesh-worker resources --cpu 1 --memory 256`. Set the worker ID and the same
state directory as the agent. Lab helpers use `.meshcompute-lab/provider-state`;
production defaults to `~/.local/state/meshcompute`. Controls need no token.
Stop-all leaves participation PAUSED and acknowledges local cleanup independently
of controller reporting. Phase 8 also reclaims containers explicitly labeled for this worker after restart.
See [provider controls](../docs/development.md#phase-7-local-provider-controls)
for complete configuration, security, offline semantics, and shutdown details.

## Phase 8 reconciliation

`make test-reconciliation` reuses the owned-controller recovery lab: stop normal
controllers/workers first, keep local PostgreSQL running, run `make dev-migrate`,
and explicitly build success/sleep images if absent. It refuses active work and
occupied ports, never resets data, and preserves results for `make dev-state`.
Select an engine with `python -m local_test.reconciliation --engine podman|docker`.

Real-engine checks cover hard worker death/restart cleanup and retry, valid active
work left untouched, missing workload LOST/release/retry or exhaustion, terminal
and unknown leftovers, reconnect cleanup, ownership safety, and idempotency.
API/engine fixtures are identified separately. Only the tiny unrelated ownership
fixture overlaps workloads. Credentials use the existing protected gitignored
`.meshcompute-lab/reconciliation-workers.json`; only owned children/fixtures are
cleaned up. Explicit reset and shutdown instructions remain unchanged.

Production workers reconcile before claims, at startup, after reconnect, and every
30 seconds without engine scans in the heartbeat path. `mesh-worker reconcile`
provides a one-pass diagnostic. Worker/attempt/job labels and immutable engine IDs
protect cleanup. Valid discovered work is never adopted or renewed; it blocks new
claims until completion/expiry. Unknown legacy containers without worker labels
need manual ownership inspection. Missing RUNNING work becomes LOST only after an
authenticated, current lease/context check; LEASED preparation is not missing work.
PAUSED/DRAINING and local offline stop-all retain priority. See
[Phase 8 details](../docs/development.md#phase-8-reconciliation) for protocol,
limits, legacy handling, at-least-once implications, and test setup.

## Observability validation

`make test-observability` reuses the recovery lab's owned-controller lifecycle,
loopback guards, credential helpers and real engine. Keep PostgreSQL running,
stop other lab controllers/agents, migrate and explicitly build images first.
The test never resets data. It validates Prometheus parsing/cardinality, persisted
gauges, real success/timeout/preemption, LOST recovery, missing-workload and
orphan-cleanup signals, image-pull failure, idempotent counters and restart reset
behavior. Missing-workload and lease backdating are explicit test fixtures;
execution, preemption, orphan removal and failed image pull use the real engine.
Results remain inspectable with `make dev-state`; the owned controller stops on
exit. Restart `make dev-up` afterward. See [observability documentation](../docs/development.md#phase-9-logs-and-metrics)
for `/metrics`, optional loopback worker metrics, structured logs and definitions.

## Provider accounts

`make test-accounts` checks the ownership migration, enrollment races, credential
expiry and revocation in a temporary PostgreSQL schema. On Linux use
`make test-accounts-live` with the matching example images to test revocation
during execution and real lease recovery. See the
[Phase 13 setup](../docs/development.md#phase-13-accounts-and-enrollment-tests).

## Execution profiles

`make test-profiles` runs focused worker tests and the accounts suite in a
temporary PostgreSQL schema. This covers all four permission sets, stale
authorization, missing and unusable runsc, legacy heartbeats and claims,
concurrent profile selection, preemption, expiry and ledger release without
gVisor. `make test-dashboard` adds Chrome coverage with Playwright installed.
`make test-continuous-unit` includes the worker tests without PostgreSQL.

For the optional Linux path see [runtime preparation](../docs/architecture/operations.md#optional-gvisor).
Use rootless Podman and a trusted checkout. Build the images explicitly.
These targets never install runsc or edit engine settings.

```bash
make examples-build-podman
make check-sandbox
make dev-migrate
MESHCOMPUTE_LAB_URL=http://127.0.0.1:8007 make test-sandbox
```

The check needs only the local success image and engine. A missing or
unusable runtime exits nonzero with a reason. `test-sandbox` needs an idle,
migrated loopback PostgreSQL lab, a free controller port and all examples.
It owns a temporary controller and uses separate saved lab identities.
It runs the six examples through both profiles, checks exit/output and argv,
timeout, host cgroup limits, profile changes during renewal, stop-all, hard
death, backdated lease expiry and ownership-checked cleanup. The diagnostic
checks identity, tmpfs, read-only root, network, engine policy, and sandbox
and gofer accounting on the host. For the standard half alone use
`.venv/bin/python -m local_test.sandbox --standard-only`.
The tests retain terminal history. Keep the lab URL and database consistent.

## Sandbox benchmark

Run on an otherwise idle Linux execution host. No database or controller
is required. Prebuild the success image with `make examples-build-podman`.
Keep power settings, VM resources, engine and runtime configuration fixed.

```bash
make benchmark-sandbox
make benchmark-sandbox BENCHMARK_ARGS="--iterations 20 --warmups 2 --output comparison.json"
make benchmark-sandbox BENCHMARK_ARGS="--standard-only --iterations 20 --output baseline.json"
```

The comparison requires a passing diagnostic. The explicit baseline option
measures standard execution only. There is no automatic fallback. All runs
use the same cached image ID, commands and fixed inputs, 0.5 CPU, 256 MiB,
no extra swap and 64 host tasks. Each workload warms up once by default,
then runs five measured iterations per profile sequentially, alternating
profile order. Tests cover startup, fixed arithmetic, seeded Monte Carlo,
memory copies, tmpfs file operations and system calls.

The console shows medians and nearest-rank p95 when there are at least
20 valid observations. JSON includes metadata, individual samples, success
fractions and summaries. Positive overhead means a higher measurement
for sandboxed work, calculated as 100 × (sandbox median / standard median − 1).
A dash or null means unavailable. Failed samples count toward the completion
rate and are excluded from timing summaries. A failed warm-up or unconfirmed
cleanup stops the run. The default report is `sandbox-benchmark.json`.

- Startup measures create through receipt of the first attached Python marker.
  Completion measures create through the final work marker. Both include
  policy verification and attach latency. Neither includes pulls, queueing,
  lease traffic, the post-work sampling delay, exit polling or cleanup.
- CPU is host cgroup `usage_usec` through the completion sample. Peak is
  `memory.peak` at that sample. Idle is `memory.current` in the minimal
  workload during the 400 ms post-work dwell, including the idle interpreter.
  These metrics include charged sandbox processes, file cache and tmpfs,
  and exclude engine or host costs outside the group. Very short work can
  finish before the first inspection. Kernel accounting can lag.
- Cleanup times the separate engine removal and stream shutdown after exit.
  File tests measure tmpfs, not physical disk throughput. VM contention,
  thermal throttling and application compatibility can dominate the results.
  Record the platform with `--platform` if it is known but absent from runsc
  arguments. This is report metadata only. A missing platform stays null.
