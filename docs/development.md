# Local functional lab and worker development

For macOS and Windows, start with [Phase 11 worker hosts](#phase-11-worker-hosts).
The [Phase 12 guide](installers.md) covers building native packages and testing
the installed background service.
The [provider guide](providers.md) covers accounts, dashboard controls,
enrollment and revocation.

Use a separate database for disposable lab identities. Direct controller
startup defaults to enrolled devices. The loopback `make dev-controller`
and `make dev-up` commands enable anonymous lab registration and listing of
unowned workers. The scheduler reset removes all workers in its database,
including owned identities. Keep real accounts and workers out of that lab.

This Linux development lab uses real APIs, authentication, PostgreSQL transactions,
and the allocation ledger. Phase 4.5 scheduler fixtures simulate worker hardware;
manual runtime checks validate real engines independently. Phase 5 execution checks
run the production worker, execute real containers, record results, and release
allocations. Helpers are local functional tests, not a broad unit-test framework.

The repo-root [local_test/ package](../local_test/README.md) is the home for these
functional tests. Workload sources and Containerfiles stay in `examples/`;
credentials and locks stay in `.meshcompute-lab/`. Existing saved identities and
state files remain compatible; moving the helpers does not require a reset.
Run helpers from the repository root using the project environment (editable
installation recommended); this lab needs the checkout's examples and migrations.
`make test-local` retains the Phase 4.5 runtime/assignment aggregate.
`make test-execution` validates the Phase 5 end-to-end path; see its workflow below.

## Requirements and startup

- Linux, Python 3.12+, Make, and the project dependencies.
- PostgreSQL 17, either already running locally or via the existing Compose file.
- Optional rootless Podman (preferred) or Docker for PostgreSQL containers, engine
  validation, and example image builds. Podman Compose also needs an installed
  Compose provider. No engine is needed for simulated scheduler scenarios when
  PostgreSQL is already available.

From the repository root:

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
cp .env.example .env  # first setup only; preserve existing settings
make dev-up
```

`dev-up` starts the existing PostgreSQL Compose service, waits for database
connectivity, applies migrations, and runs the controller in the foreground.
Ctrl-C stops the controller; the database and its volume remain. In another
terminal, use `make dev-status` to check controller health, migration revision,
and row counts.

The Makefile prefers `podman compose` when Podman is installed, otherwise
`docker compose`. Override it explicitly if necessary:

```bash
make dev-up COMPOSE='podman compose'
make dev-up COMPOSE='docker compose'
make dev-up COMPOSE=podman-compose
```

No compatibility daemon, system configuration, or container engine is installed
automatically. All commands use `.venv/bin/python` by default; override `PYTHON`
if needed. Database startup also works separately:

```bash
make dev-db-up
make dev-migrate
make dev-controller
# Stop the foreground controller with Ctrl-C, then:
make dev-down
```

`dev-down` stops the Compose database without deleting its named volume. It does
not manage a controller launched in another terminal. No containerized controller
or Kubernetes deployment is required.

For an existing local PostgreSQL instance, skip `dev-db-up`/`dev-up` and set the
same connection URL for the controller and lab:

```bash
export MESHCOMPUTE_DATABASE_URL=postgresql+psycopg://meshcompute:meshcompute@127.0.0.1:5432/meshcompute_lab
export MESHCOMPUTE_LAB_URL=http://127.0.0.1:8000
make dev-controller
```

Create that database using your normal PostgreSQL administration tools first.
Database settings use the project's `.env` support. `MESHCOMPUTE_LAB_URL` is read
from the process environment. For a different controller port, set both
`CONTROLLER_PORT` for Make and `MESHCOMPUTE_LAB_URL` for the helpers. The lab accepts
only loopback controller/DB addresses and database names beginning `meshcompute`.
This guard is not proof a database is disposable: check the target before reset.

## Reset and inspect

```bash
make dev-state
make dev-reset       # warns and requires typing RESET
make dev-reset YES=1 # explicitly acknowledge deletion, useful in automation
```

**Reset deletes all workers, jobs, attempts, allocations, and saved logical-worker
credentials in this lab.** It preserves tables, migrations, and the PostgreSQL
volume. Stop real worker agents and simulated heartbeat loops first. It does not
release individual production allocations or pretend jobs have completed.

Inspection prints JSON grouped into workers, jobs, attempts, and allocations:

- Workers: effective state, capacity/contribution/reservations/allocatable CPU and
  memory, generic executor capabilities, engine metadata, and last heartbeat.
- Jobs: state, CPU/memory requests, workload metadata, and timestamps.
- Attempts: IDs, worker/job IDs, attempt number, engine, state, timestamps, exit
  code, failure reason, bounded stdout/stderr tails, and truncation flags.
- Allocations: worker/attempt IDs and reserved CPU/memory.

It reads explicit response/diagnostic fields, never credentials or token hashes.
Direct database access is deliberate for the local lab. The provider dashboard
uses the owner-scoped API and excludes these unowned lab workers.

## Logical workers and jobs

After reset, seed three simulated workers and three jobs:

```bash
make dev-seed-workers
make dev-seed-jobs
make dev-heartbeats  # foreground heartbeat-only loop; Ctrl-C stops it
```

Default workers are A (2 CPU / 2048 MiB, Podman), B (4 CPU / 8192 MiB, Docker),
and C (8 CPU / 16384 MiB, no container capability). Default jobs request 2, 3,
and 2 CPUs with 1024 MiB each. No engine or image is required to queue these jobs.
Seed commands are deliberately not idempotent: duplicate worker aliases are
rejected, and repeated job submission creates additional jobs.

Custom fixtures can differ from the physical host:

```bash
.venv/bin/python -m local_test.lab register large --cpu 32 --memory 65536 --engine both
.venv/bin/python -m local_test.lab register paused --cpu 4 --memory 8192 --engine podman --state PAUSED
.venv/bin/python -m local_test.lab submit --name small --cpu 0.5 --memory 256
.venv/bin/python -m local_test.lab heartbeat A
.venv/bin/python -m local_test.lab claim A
make dev-state
```

Engine fixture choices are `podman`, `docker`, `both`, and `none`. Simulated
physical capacity is set to match or exceed its contribution so payloads pass
the unchanged production validation. These are **development-only claims about
hardware**, not real detection. The actual Linux worker still detects its host.

Registration saves IDs and bearer tokens to `.meshcompute-lab/workers.json`.
The directory is mode 0700, files are created atomically with mode 0600, and the
directory is gitignored. Tokens are never printed. This credential persistence
is an explicit local-development convenience; production worker behavior remains
environment-only. Do not share that directory or enable shell tracing around
credentials. Reset removes the credential file and invalidates its database
identities. Run one registration/seeding process at a time per checkout.

Each diagnostic claim is a single request. The helper heartbeat loops do not claim work.
If a claim response fails after a commit, an assignment may still exist. Helpers
inspect persisted state on failure and stop; they do not retry the claim. Inspect
with `make dev-state` before any subsequent decision. This is diagnostics, not
reconciliation or recovery.

## Functional scenarios

Stop background agents and heartbeat loops before running these commands. Each
selected scheduler scenario starts with a full explicit development reset, because
the fixtures require deterministic empty starting state (diagnostic leases now expire):

```bash
make test-scheduler YES=1
make test-scheduler-basic YES=1
make test-scheduler-concurrency YES=1
.venv/bin/python -m local_test.lab scenario stale --yes
```

Omit `YES=1`/`--yes` for an interactive reset confirmation. Failures exit nonzero
and leave data in place for inspection. The final successful scenario's data is
also retained. Scenarios use real PostgreSQL and a separately running controller;
no SQLite substitute, mocked scheduler, or production validation bypass is used.

| Scenario | Assertion |
| --- | --- |
| `basic` | A=2 CPU/4096 MiB claims job 1 (2 CPU), B=4 CPU/8192 MiB claims job 2 (3 CPU), job 3 (2 CPU) stays queued |
| `matching-order` | A pull skips incompatible, oversized and locked jobs, breaks ties by ID and claims the oldest fitting job after its lock is released |
| `cpu-rounding` | A request just above the exact CPU balance stays queued while a smaller request is assigned |
| `oversized` | CPU-oversized and memory-oversized jobs remain queued with no reservations |
| `incompatible` | A worker without a container runtime receives no work |
| `podman-only` | Simulated healthy Podman-only worker gets a container job and a LEASED attempt |
| `docker-only` | Simulated healthy Docker-only worker does likewise |
| `stale` | Backdate a fixture heartbeat in the local DB; effective OFFLINE worker cannot claim |
| `concurrent-claim` | Four workers race for one job; exactly one attempt/allocation exists |
| `single-attempt-claim` | Four guarded requests for one worker find two fitting jobs. One reservation commits, and the next job can be claimed after release |
| `oversubscription` | Six claims for one worker cannot over-reserve CPU |
| `memory-oversubscription` | Six claims for one worker cannot over-reserve memory |
| `cancellation-race` | Eight concurrent claim/cancel races each end either CANCELLED without allocations or RUNNING with exactly one allocation |

No scenario fabricates completion, allocation release, or lease expiry. The stale
scenario's SQL timestamp edit is fixture setup only; no new production endpoint
is exposed. Job `RUNNING` means assigned; attempt `RUNNING` means execution was authorized.

## Real Podman and Docker checks

```bash
make check-engines
.venv/bin/python -m local_test.engines --engine podman --require
.venv/bin/python -m local_test.engines --engine docker --require
```

The report distinguishes installed binaries/version, CLI runtime communication,
CLI rootless mode, selected API socket existence, `/_ping`, `/info`, API rootless
mode, and MeshCompute's actual `engine_usable()` result. CLI and API checks may
refer to different engines if your CLI uses a remote context. Socket checks are
local Unix-socket checks, matching the worker's implementation. Reports omit raw
engine info dumps. `PENDING` means validation did not pass; `--require` makes that
a nonzero exit. `PASS` confirms engine capability. Verify execution separately.
Podman must report `Rootless` as boolean true on the selected API socket to
pass. A different CLI context cannot establish the socket's execution mode.

If Podman is installed but its rootless socket is inactive, these are explicit
operator actions (the helpers never run them):

```bash
podman --version
podman info --format json
systemctl --user enable --now podman.socket
systemctl --user status podman.socket
```

The usual rootless path is `$XDG_RUNTIME_DIR/podman/podman.sock`, falling back to
`/run/user/<uid>/podman/podman.sock`. For a non-systemd development session, the
operator can instead run a foreground service:

```bash
podman system service --time=0 "unix://$XDG_RUNTIME_DIR/podman/podman.sock"
```

See [Podman's API service documentation](https://docs.podman.io/en/latest/markdown/podman-system-service.1.html)
for rootless socket activation and [Podman info](https://docs.podman.io/en/latest/markdown/podman-info.1.html)
for runtime information. The service uses a Docker-compatible API. Do not expose
engine sockets to workloads or enable a network listener for this lab.

Docker uses `/var/run/docker.sock` by default. Rootless Docker often needs an
explicit socket override. Use the same overrides for diagnostics and the worker:

```bash
export MESHCOMPUTE_WORKER_PODMAN_SOCKET=/run/user/1000/podman/podman.sock
export MESHCOMPUTE_WORKER_DOCKER_SOCKET=/run/user/1000/docker.sock
make check-engines
# Or a one-off diagnostic:
.venv/bin/python -m local_test.engines --engine docker --socket /var/run/docker.sock
```

Docker's `/info` reports rootless mode through `SecurityOptions`; see the
[Docker Engine API documentation](https://docs.docker.com/reference/api/engine/version-history/).
No installation, service start, permission change, or engine configuration change
is performed by diagnostics. Engine absence does not block simulated scenarios.

## Example OCI workloads

Each of the six runnable examples has a `Containerfile` and Python source. Their
images use `python:3.12-slim`, run as an unprivileged numeric user, and require no Python
packages beyond the standard library. Build contexts contain only the example.

| Example | Default behavior / configuration |
| --- | --- |
| `success` | Prints deterministic output, exits 0 |
| `failure` | Prints an intentional stderr message, exits 7 |
| `sleep` | Sleeps 2 seconds; `--seconds` 1–60 |
| `cpu-burn` | One CPU loop for 1 second; `--seconds` 1–60 |
| `memory-hold` | Holds 16 MiB for 2 seconds; `--mib` 1–256 and `--seconds` 1–60 |
| `monte-carlo` | Seeded pi estimation, 100,000 samples, seed 42; `--samples` 1–1,000,000 and `--seed` |

Build and validate sources:

```bash
make examples-check          # bounded host Python runs; does not validate OCI builds
make examples-build-podman   # six workloads plus the test-only volume fixture
make examples-build-docker   # same workloads and test fixture, using Docker
.venv/bin/python -m local_test.examples build --engine podman --name success
podman build -f examples/success/Containerfile -t localhost/meshcompute-success:dev examples/success
docker build -f examples/success/Containerfile -t localhost/meshcompute-success:dev examples/success
```

Build commands may fetch the base image using the developer's engine. Phase 5
workers use a local image first, and attempt a noninteractive pull only if missing. Images are tagged `localhost/meshcompute-<example>:dev`. Missing
engines produce a clear pending message and nonzero build exit, not a simulated
build success. Sources can still be checked without an engine.

Optional **manual** image validation, outside MeshCompute:

```bash
podman run --rm --network=none --cpus=1 --memory=128m --pids-limit=64 \
  --read-only --cap-drop=ALL --security-opt=no-new-privileges localhost/meshcompute-success:dev
podman run --rm --network=none --cpus=1 --memory=128m --pids-limit=64 \
  --read-only --cap-drop=ALL --security-opt=no-new-privileges localhost/meshcompute-memory-hold:dev \
  python /app/main.py --mib 32 --seconds 5
```

The same commands work with `docker` in place of `podman` when supported. The
failure image should exit 7, not 0. Keep memory requests below the manual engine
limit. These are bounded development examples, not host-exhaustion tests. The
MeshCompute execution, timeout, output, and completion path is tested separately
with the Phase 5 commands below.

## Later physical-device testing

The logical-worker lab does not establish real host isolation, CPU/memory
enforcement, or remote-engine correctness. Later, start the existing real agent
on each Linux device using its own registration/environment and a secured
controller URL, then validate actual engine probes on those hosts. Devices still
use outbound heartbeats/claims. Keep local simulated fixtures and credentials
separate; do not run destructive lab helpers against that environment.

## Repeatable real-environment validation

The following commands retain the Phase 4.5 diagnostic behavior. Use the local PostgreSQL/controller and a
working Podman installation with the six local example images. Run sequentially
on small development machines; the defaults suit a 4-CPU Chromebook with limited
available RAM and no swap. No helper installs software or changes engine/system
configuration. Existing loopback-only controller/database guards still apply.

Before testing, build missing example images explicitly with
`make examples-build-podman`. Preserve existing `.env` and database settings.
The primary three-terminal workflow is:

```bash
# Terminal 1: leave the controller running
make dev-up COMPOSE=podman-compose

# Terminal 2: after the controller is ready, leave the actual agent running
make dev-real-worker

# Terminal 3: wait for the first HEALTHY heartbeat (normally within 5 seconds)
make dev-state
make test-local
make dev-state                   # results remain persisted
```

If PostgreSQL is already running locally, Terminal 1 can use `make dev-controller`.
`test-local` runs `test-local-runtime` then `test-local-assignment`, in order:

| Aggregate | Ordered checks |
| --- | --- |
| `make test-local-runtime` | Required Podman API diagnostic, example source checks, six restricted Podman runs, cgroup limits probe |
| `make test-local-assignment` | Controller/database status, one real-worker assignment validation |

Each aggregate stops on the first failure, including under `make -j`. They never
install software, build or pull images, start persistent services, or reset data.
Destructive `test-scheduler*` scenarios are excluded and retain their explicit
reset workflow. Run only one aggregate at a time; independently requesting
multiple Make targets with `-j` can still run those separate targets concurrently.

For diagnosis, each existing command is still available:

```bash
make check-engines                # report both engines; PENDING is not PASS
.venv/bin/python -m local_test.engines --engine podman --require
make examples-check
make examples-run-podman
make check-container-limits
make dev-status
make dev-state
make test-real-worker             # one-shot: requires a clean lab
```

The runtime aggregate is repeatable without changing scheduler state. The
assignment aggregate (and thus `test-local`) needs a clean lab on rerun. Its
diagnostic claim does not renew; after about 30 seconds plus a recovery scan the
reservation is released and this max-attempts=1 job fails. The diagnostic helper
still requires empty attempt history; inspect results and use a separate clean
lab or explicitly reset disposable data before rerunning it.

These helpers currently target a local controller. Future remote functional
testing requires its own explicit configuration and safeguards; the existing
localhost-only controller/database guards remain in force. No remote test
framework is provided.

For Podman, enable its rootless API socket explicitly as described above if it
is inactive. Both the CLI and API should work: API probe success alone does not
establish that CLI image/container commands work from the current environment.

On one Debian 13 Crostini Chromebook, Compose failed with a Netavark nftables
error and succeeded with this **optional, per-command workaround**:

```bash
NETAVARK_FW=iptables make dev-db-up COMPOSE=podman-compose
```

This is an observation, not a universal fix or a global default. The helpers do
not set it, install firewall tools, or alter system configuration. Diagnose other
networking failures separately.

### Sequential OCI image and kernel-limit checks

`examples-run-podman` runs existing `localhost/meshcompute-<example>:dev` images
one at a time, with no pulls. Missing images fail with the build command. All runs
use `--network=none --cpus=1 --memory=128m --pids-limit=64 --read-only
--cap-drop=ALL --security-opt=no-new-privileges`. The helper uses local Podman
(`--remote=false`), without host mounts or privileged mode.

Expect six PASS lines and `6/6 checks passed; 0 failed`. The failure example must
exit **7** and print its intentional-failure marker; all others must exit **0**.
Container state inspection separates startup/engine/OOM errors from the expected
workload failure. The helper bounds each attached run to 30 seconds and engine
operations to 15 seconds. It removes only its own randomly named container after
each check, including failures, Ctrl-C and SIGTERM. A cleanup failure is nonzero
and names the container for manual inspection; remaining checks stop to avoid
overlapping workloads. No pruning or unrelated removal occurs. Abrupt
SIGKILL/host shutdown cannot guarantee cleanup.

`check-container-limits` uses the success image to read `cpu.max`, `memory.max`,
and `pids.max` from `/sys/fs/cgroup` inside a container with the same restrictions.
Expect a CPU quota/period ratio of **1**, memory **134217728**, and PID limit **64**.
The CPU period need not be 100000. Missing cgroup v2 files, unlimited values,
invalid output, mismatches, and unsupported environments fail nonzero. This
validates **configured kernel limits**, not a stress test or comprehensive
isolation audit. The helper applies the same timeouts and cleanup policy.

These manual-engine runs are separate from MeshCompute execution. They do not
submit jobs or exercise worker result reporting.

### Real heartbeat agent and one explicit assignment

`dev-real-worker` registers/reuses `lab-real-local`, stored separately from
simulated aliases in `.meshcompute-lab/real-worker.json`. It reuses the lab's
atomic credential writes (directory 0700, file 0600, gitignored). Credentials go
only into the production worker's environment, never its arguments or output.
A Linux advisory lock, retained by the actual agent, prevents duplicate
helper-managed agents for this identity in the same checkout. Do not copy this
credential file to another checkout or start a second agent manually with it.
Lock files remain on disk; the kernel releases locks when their processes exit.

The helper defaults to **1 CPU / 256 MiB**, and requires the actual Podman API
probe to pass before registration. It then runs the production
heartbeat implementation, including real host detection, contribution clamping,
engine probes, the 5-second heartbeat cadence, and signal handling. Override
initial contributions explicitly for a new identity:

```bash
MESHCOMPUTE_WORKER_CPU_LIMIT=2 MESHCOMPUTE_WORKER_MEMORY_LIMIT_MB=512 make dev-real-worker
```

After provider state exists, use `mesh-worker resources` with the matching worker
ID and lab state directory to change contribution; environment limits no longer
overwrite persisted settings. See the Phase 7 workflow below.

Existing worker socket environment settings apply. An explicit
`MESHCOMPUTE_WORKER_CONTAINER_ENGINE=docker` or `auto` uses production detection
semantics, but `test-real-worker` deliberately requires advertised Podman
capability. The contribution is **scheduler configuration**, not OS enforcement;
manual Podman checks above validate actual container kernel limits.

`test-real-worker` requires the helper-managed agent to be running, freshly
HEALTHY, container/Podman-capable, and contributing at least 0.5 CPU / 128 MiB.
It checks that the saved identity matches the configured database. Stale
credentials fail with guidance instead of silently registering replacements.
Keep other job submitters and claimers stopped during this check. Preflight
refuses any queued/running jobs, attempts, or allocations anywhere in the lab;
it does not erase or modify existing work. Concurrent copies of this check in
one checkout are also refused.

It submits one success-image job (0.5 CPU / 128 MiB), rechecks for competing work,
makes exactly one explicit authenticated claim through the production worker's
`claim_once` implementation, and verifies the returned
assignment plus the database's RUNNING job, LEASED attempt number 1, and matching
allocation. Expected final message:

```text
Assignment validated; this diagnostic does not execute containers. Use make test-execution for Phase 5.
```

Submission/claim failures are never automatically retried. An ambiguous claim
triggers persisted-state inspection; if inspection is unavailable, run
`make dev-state` before deciding what to do next. Interruptions may also leave a
queued or assigned job. This is diagnostics, not reconciliation.

Results remain for inspection. A second diagnostic run refuses existing attempt
history as well as active jobs/reservations.
This diagnostic claim does not renew: its lease expires and controller recovery
releases the reservation. **Stopping a heartbeat worker does not itself release
reservations.** Inspect `make dev-state` after recovery. Use a separate clean
lab for another diagnostic, or explicitly `make dev-reset` only if all local
work can be deleted; stop agents first. Reset removes simulated, real, and recovery credential
files. After a reset, restart
`make dev-real-worker` (new identity) and repeat the test. For a database reset
performed outside the helper, stop the agent and remove only the stale
`.meshcompute-lab/real-worker.json` after confirming the reset and DB/URL pairing.
Never reset automatically to resolve a configuration mismatch.

For shutdown, Ctrl-C the worker and controller in their respective terminals;
`make dev-down` optionally stops Compose PostgreSQL while retaining its volume.


## Phase 5 container execution

Keep PostgreSQL and the controller running in Terminal 1. Build the six example
images explicitly if they are missing. Stop `dev-real-worker` in Terminal 2:
`work-once` sends and maintains its own real heartbeats, waits for its first
confirmed heartbeat, then claims at most one job. It exits cleanly on no work.
Do not run competing submitters/claimers while validating a local lab.

```bash
# Terminal 1
make dev-up COMPOSE=podman-compose

# Terminal 2: no separate heartbeat agent needed
make examples-build-podman        # explicit setup, only if images are missing
make dev-status
make dev-state                   # check for existing queued/running jobs/reservations
make test-execution
make dev-state                   # terminal results remain available
```

`make test-execution` runs sequentially with 0.5 CPU / 128 MiB requests (64 MiB
for the memory-over-limit case) on a real worker contributing 1 CPU / 256 MiB.
It uses the existing protected real-worker identity and helper locks. It refuses
active jobs/reservations and a running heartbeat helper, never resets data, and
checks images before submitting. Terminal history is allowed: successful runs
can be repeated without reset. An assignment-only reservation now expires; wait
for controller recovery and inspect it before proceeding. Pre-Phase6 unleased
reservations require inspection before migration, not invented lease deadlines.
**Stopping a heartbeat agent does not itself release reservations.**

The scenarios cover success, intentional exit 7 with stderr, sleep timeout, CPU
burn, memory hold, bounded memory exhaustion, deterministic Monte Carlo output,
actual cgroup v2/security settings, exact argv, and separate 64 KiB output tails.
Each result must have one attempt even with `max_attempts=3`, the expected engine,
terminal job/attempt, no allocation, and no container. CPU/memory scenarios inspect
live engine settings; the kernel probe also checks effective capabilities,
no-new-privileges, seccomp, UID/GID, network interfaces, CPU/memory/PID/swap limits,
and writable temporary paths. It is not a comprehensive isolation audit.
Duplicate start/result reports and conflicting results are also checked.

```bash
# Diagnose one scenario, or explicitly select another available engine
.venv/bin/python -m local_test.execution --scenario success --engine podman
.venv/bin/python -m local_test.execution --scenario timeout --engine auto
.venv/bin/python -m local_test.execution --engine docker
make examples-build-docker        # separate explicit setup if needed
```

Expected output includes `PASS success: SUCCEEDED, engine=podman, ...` and
`PASS timeout: TIMED_OUT, ...`; failure and memory-over scenarios correctly pass
with a FAILED attempt. The CLI returns zero when a workload's terminal result
was successfully recorded, including workload failure; operational/reporting
failures return nonzero. The functional helper checks the expected outcome.

To execute one manually submitted job using the local protected identity:

```bash
.venv/bin/python -m local_test.lab submit --name phase5-success --cpu 0.5 --memory 128
make dev-work-once
make dev-state
# Use the attempt UUID printed by the worker/state inspection:
curl http://127.0.0.1:8000/v1/attempts/ATTEMPT_UUID
```

`dev-work-once` defaults to Podman and 1 CPU / 256 MiB; the same explicit
`MESHCOMPUTE_WORKER_*` contribution/engine overrides as `dev-real-worker` apply.
The production command is `mesh-worker work-once` (or
`.venv/bin/python -m worker.main work-once`) using existing worker ID/token and
controller settings from its environment. Production stores no credentials.
The default `mesh-worker` remains heartbeat-only; `mesh-worker claim` remains a
single diagnostic claim without execution. Work is sequential; a Linux abstract
socket prevents simultaneous `run` or `work-once` executors for one identity on one host.
Do not share an identity across hosts or bypass helper locks.

### Phase 5.1 failure-path checks

`make test-execution` includes four additional scenarios without replacing the
existing ten. Build the test-only metadata image explicitly before the full run:

```bash
.venv/bin/python -m local_test.examples build --engine podman --name test-volume
# Or build all six workloads plus this fixture with make examples-build-podman.
.venv/bin/python -m local_test.execution --scenario image-failure
.venv/bin/python -m local_test.execution --scenario policy-rejection
.venv/bin/python -m local_test.execution --scenario oversized-result
.venv/bin/python -m local_test.execution --scenario name-collision
```

All four use a real local controller/PostgreSQL and real worker heartbeat/claim.
The helper checks the initial LEASED attempt and allocation before invoking the
unchanged production execution coordinator in a bounded child process. This
allows fixture setup between claim and execution; no engine or result is mocked.
Use `--engine podman` or `--engine docker` to select an available local engine.

| Scenario | Fixture and assertion | End state / cleanup |
| --- | --- | --- |
| `image-failure` | A missing image references a randomly reserved, non-listening loopback port. The real engine's acquisition fails quickly without external registry/DNS dependencies. | FAILED / IMAGE_PULL_FAILED; both start timestamps null, allocation removed, no container. |
| `policy-rejection` | `localhost/meshcompute-test-volume:dev` is a tiny `FROM scratch` image declaring `/data` as a volume. Its metadata exists in the real engine; the worker must reject it before launch. | FAILED / SECURITY_POLICY_UNSUPPORTED; no start timestamps, allocation or container. Security policy stays unchanged. |
| `oversized-result` | The assigned worker's authenticated result request contains more than the 800 KiB body limit. HTTP 413, rather than field-validation 422, must leave the entire job, attempt and allocation unchanged. The body is never printed. | At the assertion: still LEASED, with the original allocation and timestamps. Then the real success workload executes normally to finish SUCCEEDED and release the reservation; no artificial release. |
| `name-collision` | Direct fixture setup creates an unstarted container with the expected attempt name but only a unique test-ownership label. After worker execution, its ID, configuration and state must still match. | FAILED / CONTAINER_CREATE_FAILED; valid terminal result recorded and allocation removed. Only after proving preservation does the harness remove its fixture by ID and verified test label, independently of production cleanup. |

Image failure, policy rejection and collision validate real engine interactions;
the 413 assertion validates controller/API behavior (its subsequent success run
uses the real engine). Every scenario checks exactly one attempt despite
`max_attempts=3`, a clean child exit, terminal results, and final container cleanup.
They reuse existing credentials, locks, local guards, state inspection and failure
handling. The existing cancellation-race check normalizes snapshot UUIDs before
matching allocations; this corrects a test-only false failure when a claim wins.
Tests never build images or reset data automatically. Results remain available for inspection; successful runs can be repeated without a reset.

### Execution policy and limits

The requester runtime remains `container`. `ContainerExecutor` selects the
configured engine immediately before execution. `auto` prefers verified rootless
Podman, then Docker. Explicit `podman` and `docker` never fall back. Adapters share a local
Docker-compatible Unix API implementation; Podman's adapter also verifies its
native capability sets. CLI contexts and host registry configuration are not
passed to workloads. Existing local images are pinned by image ID. Missing images
are pulled noninteractively with a 120-second overall acquisition deadline and
bounded progress parsing. No registry credential protocol is added. Image-declared
volumes are rejected to avoid unbounded anonymous storage.

Every execution uses numeric UID/GID 65532:65532, no network, a read-only root,
all capabilities dropped, no-new-privileges, 64 PIDs, the reserved CPU quota and
memory in MiB, and memory+swap equal to memory (no extra swap). CPU uses a 100000
microsecond period; nonrepresentable requests or quotas below the kernel's 1000
microsecond minimum fail safely. Configuration is inspected before launch.
Engine defaults for seccomp and SELinux/AppArmor remain enabled where available.
No privileged mode, host namespace, host bind, device, socket, or host credential
injection is offered. Image commands are replaced with the submitted argv exactly,
without an implicit shell. Incompatible images fail instead of relaxing policy.

`/tmp` and `/mesh/work` each have an isolated 16 MiB tmpfs with
nosuid/nodev/noexec; shared memory is capped at 16 MiB. Memory cgroups also bound
temporary RAM usage. Image healthchecks and container restart policies are disabled.
There is no artifact persistence. Contribution settings configure the scheduler;
Phase 5 applies each reservation to a container. Manual Podman limit checks remain
an independent way to validate kernel enforcement. Containers are not a perfect
security boundary, and provider hosts remain able to inspect workload data.

Output is attached before launch with separate stdout/stderr, drained in small
chunks, and retained as at most 64 KiB UTF-8 per stream. Invalid UTF-8 and NUL are
replaced; truncation flags identify dropped bytes. Engine log persistence is
disabled to prevent unbounded host log files. PostgreSQL/API enforce the same
byte limit, and attempt mutation bodies are capped at 800 KiB before JSON parsing
(to allow escaped JSON). No full log service is implemented.

The execution deadline includes container start and running time. On expiry the
worker requests a two-second stop grace, kills if still running, confirms exit,
and removes the container. Engine operations have bounded timeouts. Cleanup checks
the current attempt's ownership label and deletes by inspected container ID,
including partial creation. A colliding existing name is never adopted or removed.
Images are cached; no unrelated volumes, networks, or containers are pruned.

### Result protocol and remaining limits

Worker-authenticated endpoints use the existing worker ID and bearer token:

- `POST /v1/workers/{worker_id}/attempts/{attempt_id}/start` with
  `{"container_engine":"podman"}` authorizes LEASED → RUNNING and records start
  timestamps. Repeating it with the same engine returns the existing timestamps
  only while the lease remains valid.
- `POST /v1/workers/{worker_id}/attempts/{attempt_id}/result` records state,
  engine, exit code, stable failure reason, bounded output, and truncation flags.
  The exact same terminal report is idempotent; conflicting outcomes or fields
  return 409 without rewriting history.
- `GET /v1/attempts/{attempt_id}` exposes result metadata and bounded output,
  never worker credentials. Requester reads/submissions remain local-MVP APIs
  without requester authentication; do not expose them to the internet.

The container starts only after a confirmed start response. Start and result
requests may retry the same payload up to three times on transient/ambiguous
responses; claims and engine starts are never blindly retried. If ambiguity
remains, the worker stops and requires inspection. No further job is claimed.

Success maps to attempt/job SUCCEEDED. Nonzero exit maps to FAILED; timeout maps
to attempt TIMED_OUT and job FAILED. Engine/image/policy failures can end a LEASED
attempt as FAILED without start timestamps. Completion timestamps, both terminal
states, and allocation deletion commit in **one PostgreSQL transaction**. Local
container exit alone never releases a server reservation. Cleanup happens before
result reporting; unresolved cleanup keeps the reservation and emits inspection
guidance rather than assuming the workload is gone.

Ctrl-C/SIGTERM during execution cleans up the current container and attempts a
FAILED/WORKER_INTERRUPTED result while ownership remains valid. Phase 6 now
recovers expired reservations after SIGKILL, host loss, or unresolved controller
communication. Only LOST and PREEMPTED attempts are retryable; ordinary Phase 5 failures remain
terminal even with `max_attempts=3`. Lease loss cleans up without reporting
WORKER_INTERRUPTED. Phase 7 adds explicit provider preemption; Phase 8 adds startup/reconnect reconciliation.
For shutdown, stop the worker and controller with Ctrl-C, then optionally
`make dev-down COMPOSE=podman-compose`; the database volume remains.

### Phase 5 migration check

Run this only on a separate disposable database, before creating execution history:

```bash
.venv/bin/python -m alembic upgrade head
.venv/bin/python -m alembic check
.venv/bin/python -m alembic downgrade 0004
.venv/bin/python -m alembic upgrade head
.venv/bin/python -m alembic check
```

Migration 0005 adds bounded attempt results without changing earlier migrations.
Downgrade refuses non-LEASED attempt history because Phase 4 cannot represent it;
never discard existing results automatically to make a migration check pass.


## Phase 6 leases and failure recovery

Claims atomically reserve resources and create a 30-second ownership lease.
Assignments and authenticated `POST /v1/workers/{worker_id}/attempts/{attempt_id}/renew`
responses include `lease_expires_at`, `lease_duration_seconds`, and
`renew_after_seconds` (10). Timing policy lives in
`controller/services/lease_policy.py`. The attempt read API includes the deadline.

The controller uses PostgreSQL time after acquiring worker → job → attempt locks.
Start, renew, and active result reports return HTTP 409 at or after expiry, even
before the reaper runs. Identical already-recorded terminal reports remain
idempotent after their historical deadline. Workers cannot report LOST or
LEASE_EXPIRED. Heartbeat freshness measures worker health; it never renews an
attempt or substitutes for ownership.

A FastAPI lifespan task scans persisted active deadlines every five seconds,
re-locks/re-checks each candidate, then atomically marks LOST/LEASE_EXPIRED,
sets completion time, deletes the allocation, and either requeues the job or
fails it. Competing controllers serialize through database locks; no in-memory
ownership state is required. Shutdown cancels and awaits the task and its bounded
DB scan. Restart immediately scans persisted deadlines without waiting for a
worker, claim, or manual recovery request.

LOST recovery (and Phase 7 PREEMPTED reporting) uses the retry policy: if the highest attempt number is
below `max_attempts`, the job becomes QUEUED with a null completion time. The
next normal claim creates the next attempt; claim also defensively enforces the
limit. At exhaustion the job becomes FAILED. Job `started_at` retains its first
actual start; a never-started LEASED attempt can leave it null. Normal failure,
timeout, image, policy, and interruption results remain terminal without retry.

The worker starts its lease keeper immediately after claim, before image work,
and renews through execution, capture, cleanup, and terminal reporting. It uses
a conservative monotonic deadline anchored to request-send time, with timings
from the protocol, so network latency cannot extend its local ownership. Transient
renew failures retry at a bounded cadence. Rejection or deadline expiry cancels
execution and removes only the current attempt's owned container. It sends no
stale terminal result and makes no assumption that the controller has released
the allocation. Claim requests themselves are still never blindly retried.

Hard death can leave a provider-side orphan running after controller recovery:
the controller cannot reach into an unavailable provider engine. The orphan may
exit naturally or stop with its engine/host. Retries can overlap it: execution is
**at least once**, not exactly once. Phase 8 worker reconciliation cleans stale owned containers on startup/reconnect;
the controller itself still cannot reach an unavailable provider engine.

### Recovery validation

This suite needs real PostgreSQL, a migrated idle local lab, and the existing
success/sleep images on a real Podman or Docker API. Stop other controllers and
agents for this database first. Unlike `test-execution`, `test-recovery` owns a
short-lived controller child so it can safely test shutdown/restart; an occupied
controller port is rejected. It never stops unrelated processes or resets data.

```bash
# Stop the normal foreground controller/agents with Ctrl-C first.
make dev-db-up COMPOSE=podman-compose
make dev-migrate
make examples-build-podman             # explicit, only if needed
make dev-state                        # database inspection works without controller
make test-recovery
make dev-state                        # retained terminal attempts, including LOST
# Return to the ordinary lab afterward:
make dev-up COMPOSE=podman-compose
```

Use `.venv/bin/python -m local_test.recovery --engine podman` (or `docker`) to
require a particular engine; default auto prefers Podman. Tests run sequentially
and use 0.5 CPU / 128 MiB workloads, with real workers contributing 1 CPU / 256 MiB.
Allow several minutes. Recovery identities use the same protected atomic storage
conventions in `.meshcompute-lab/recovery-workers.json`; no production credential
persistence changed. A successful run can be repeated with terminal history.
Failures preserve state; inspect it and wait for recovery or explicitly reset
only disposable data. Ctrl-C stops owned children; no automatic state reset.

| Check | Evidence |
| --- | --- |
| Renewal | Real 40-second sleep crosses its initial lease while RUNNING, deadline advances, heartbeat stays healthy, allocation remains until success |
| LEASED expiry | Diagnostic claim plus test-only SQL backdating; LOST, no allocation, QUEUED despite fresh real heartbeats |
| Hard death/retry | SIGKILL an owned real worker after renewal; LOST then a different worker executes attempt 2 successfully; test-owned orphan inspected and removed by matching label |
| Exhaustion | Two expired claims with max_attempts=2 end FAILED; no third attempt |
| Expiry authority/auth | Wrong/missing credentials rejected; stale renew/start/result cannot revive an expired attempt; stale result cannot alter attempt 2; workers cannot forge LOST |
| Restart | Owned controller stopped, persisted lease backdated; real ASGI endpoints without lifespan prove rejection before reaping; restarting the controller recovers automatically |
| Result/recovery ordering | API-only result fixture wins before recovery and survives historical expiry; competing DB recovery transactions preserve LOST against later result |
| Lease loss on worker | Controller outage reaches the monotonic deadline; a separate real workload gets explicit renewal rejection. Both remove their containers without stale terminal reports |

Backdating and direct API result fixtures are explicitly test setup, not simulated
engine validation. The real execution paths use production CLI/engine adapters.
The harness removes only its strictly labeled orphan fixtures; successful results
and LOST history remain in PostgreSQL. Existing `make test-scheduler` (explicit
reset) and `make test-execution` remain separate commands and retain their checks.
The optional Crostini `NETAVARK_FW=iptables` workaround above remains per-command,
not a global default. All controller/database guards stay localhost-only.

### Phase 6 migration

Migration 0006 adds the `(state, lease_expires_at)` recovery index and requires a
non-null deadline for active LEASED/RUNNING attempts. It deliberately fails if
pre-Phase6 active unleased attempts exist. Stop old controllers/workers and
inspect their reservations; use a separate database or explicitly reset a
confirmed disposable lab. No deadlines are invented for ambiguous old ownership.
Existing terminal history and saved identities remain compatible. Downgrade
refuses active leases or LOST history; test upgrade/check/downgrade 0004/upgrade/
check only on a separate empty disposable database, using the commands above.


## Phase 7 local provider controls

Use the same Linux account, worker ID, and state directory as the running worker.
The commands below need **no bearer token**. Execution and heartbeat agents still
receive credentials only through their environment.

```bash
export MESHCOMPUTE_WORKER_ID=<your-worker-UUID>
mesh-worker status
mesh-worker pause
mesh-worker resume
mesh-worker drain
mesh-worker resources --cpu 1 --memory 256   # logical CPUs and MiB, zero allowed
mesh-worker stop-all
```

With the local lab helpers, also set:

```bash
export MESHCOMPUTE_WORKER_STATE_DIR="$PWD/.meshcompute-lab/provider-state"
# Set MESHCOMPUTE_WORKER_CONTROLLER_URL too if your controller is not localhost:8000.
```

`status` prints provider intent, configured contributions/engine, controller
reachability, and the current live execution session (including whether local
cleanup is confirmed). It does not enumerate engine containers. A missing live
session is not evidence that no orphan exists. The health probe is bounded and
unauthenticated; status does not need controller availability.

Provider settings live at `$XDG_STATE_HOME/meshcompute/<worker-id>/provider.json`
(default `~/.local/state/meshcompute/...`), or under `MESHCOMPUTE_WORKER_STATE_DIR`.
Directories are 0700; files/locks are 0600, owner checked, symlinks rejected.
Writes use a locked atomic replacement with fsync. The file contains only
participation, CPU/MiB contribution, revision, and stop-request sequence—no token.
On first use it is initialized from worker environment limits (default zero).
Thereafter stored limits take precedence; use `resources` to change them. Physical
capacity still caps advertised contribution. Settings survive process restart.
Lab helpers isolate these files under the gitignored `.meshcompute-lab/`; reset
invalidates identities but does not erase provider intent for old worker IDs.

Pause and drain both prevent new **local claims** immediately and advertise
PAUSED/DRAINING on the next heartbeat update. Existing execution and renewal
continue. DRAINING remains set after completion until resume. Resume requests
HEALTHY participation; actual engine health and stale/OFFLINE policy still apply
through `effective_worker_state()`. Live heartbeats notice setting changes on a
short local poll rather than requiring an agent restart. A controller outage
can delay advertisement, but cannot undo local intent.

Resource reductions update the next heartbeat's advertised contribution. In
`run`, the worker also preempts its active attempt if the new CPU or memory limit
cannot cover it. The `work-once` Phase 7 checks still exercise its legacy behavior
of letting an admitted attempt finish. Controller allocatable capacity floors at
zero until the remaining reservations fit.

`stop-all` persists PAUSED and a new stop-request sequence, then requests a local
cleanup acknowledgement from the live execution session. A same-user Linux
Unix socket exposes only session status/cleanup acknowledgement; it is not a
remote control API. The execution coordinator notices the persisted request,
cancels execution (including image/start preparation), and runs the existing
attempt-label-verified stop/kill/cleanup path. Phase 8 additionally scans explicitly worker-labeled containers for local reclaim;
it never adopts execution or touches unrelated containers. The monotonic stop sequence also covers a claim already in flight.
Normal SIGINT/SIGTERM in `work-once` can report `WORKER_INTERRUPTED`.
In `run`, a live attempt can report `PREEMPTED` after cleanup. Stop-all leaves
participation PAUSED until explicitly resumed.

Local cleanup does not await HTTP reporting. The command waits for local cleanup
confirmation with a bounded timeout and reports failure if it cannot confirm;
unavailable/unresponsive engines cannot be promised to reclaim resources.
With a valid lease, the worker then reports PREEMPTED/PROVIDER_PREEMPTED through
the existing authenticated result endpoint. This is valid from LEASED or RUNNING;
only the assigned worker may do so. Identical reports are idempotent, conflicting
reports fail, and expired ownership cannot overwrite LOST or a later attempt.

The result, allocation deletion, and retry decision commit together under the
existing worker → job → attempt locks. If attempts remain, job state becomes
QUEUED with no completion timestamp; otherwise FAILED. First job start time is
preserved. Normal claim creates the next numbered attempt, never exceeding
`max_attempts`. LOST and PREEMPTED share the retry decision; normal FAILED and
TIMED_OUT outcomes remain terminal.

If the controller is unavailable, stop-all still removes the local container.
The worker may make bounded idempotent PREEMPTED report retries while its lease
remains valid; it never claims server-side release without confirmation. If
reporting stays unavailable, renewal stops when work-once exits, and persisted
lease expiry/recovery later records LOST and retries/fails normally. No durable result outbox is implemented. Phase 8 adds orphan cleanup and
startup/reconnect reconciliation; at-least-once overlap remains possible.

No migration 0007 is needed: attempt states are stored as VARCHAR(16), with no
state-enumeration database constraint, and existing result fields/indexes suffice.
`alembic check` should remain clean at head. Do not run older code against new
PREEMPTED history; downgrade validation belongs only in an empty disposable DB.

### Provider-control validation

Stop other controllers and agents for this lab, keep PostgreSQL running, and
build the existing success/sleep images explicitly if missing:

```bash
make dev-db-up COMPOSE=podman-compose
make dev-migrate
make dev-state
make test-provider
make dev-state
```

The suite reuses the recovery harness's owned controller lifecycle so it can
stop/restart only its own controller for the offline check. It refuses an occupied
controller port or active lab jobs/reservations, never resets data, and retains
results. Select an engine with `python -m local_test.provider --engine podman`
(or `docker`); auto prefers Podman. Provider test identities use the existing
protected credential conventions in `.meshcompute-lab/provider-workers.json`.

Tests include a post-claim/pre-launch stop/resume fixture using the real worker
execution path, plus real heartbeats/CLI/engine execution for pause/resume and restart
persistence, drain, reduced capacity, online stop-all and second-worker retry,
repeated PREEMPTED exhaustion, and offline immediate cleanup followed by LOST
recovery. CPU/MiB requests stay small (0.5 CPU/128 MiB). The ownership assertion
briefly runs a separate restricted 0.1 CPU/64 MiB sleep fixture alongside the
workload; only the harness removes it after checking its separate fixture label.
Offline lease backdating is explicitly a test-only SQL fixture; result reporting
is never fabricated. Existing test-scheduler (explicit reset), test-execution,
and test-recovery remain separate, with their original semantics/checks.

Afterward, `make dev-up COMPOSE=podman-compose` returns to the ordinary lab.
Ctrl-C stops owned test children. Inspect retained state after failures; reset
only explicitly confirmed disposable data. The optional Crostini
`NETAVARK_FW=iptables` workaround remains per-command, not a global default.
All lab controller/database restrictions remain localhost-only.

## Phase 8 reconciliation

Workers compare a bounded local engine inventory with an authenticated
`POST /v1/workers/{worker_id}/reconcile` snapshot before the first heartbeat,
before diagnostic/execution claims, every 30 seconds, and after heartbeat
connectivity failures. Scans run separately from heartbeats and lease renewal.
`mesh-worker reconcile` runs one explicit comparison using the normal worker
configuration and credentials. No claim is retried automatically.

New containers carry attempt, job **and worker** UUID labels. Discovery filters
by the attempt label, validates UUIDs, and inspects immutable engine IDs. Cleanup
rechecks all ownership labels; names alone never authorize deletion. Discovered
containers are removed without deleting attached engine volumes, whose ownership
cannot be established by discovery. Container tmpfs disappears with the container. Containers
labeled for another worker, unrelated containers, and malformed/unattributable
legacy containers are not deleted. Legacy attempt/job-only containers are cleaned
only when this worker's authenticated controller snapshot confirms ownership;
unknown legacy containers block new claims and require manual ownership inspection.
Auto mode scans both usable engines; explicit engine mode scans only that engine.
Keep the original engine socket configuration when recovering a worker. An
unavailable engine never proves that its workloads are missing.

A matching active container is left alone; discovery does not adopt execution,
renew its lease, or replay a result. Its outstanding reservation blocks new
local claims. The original live executor may finish it, or lease recovery later
makes it eligible for cleanup. Terminal/unknown/expired local work is removed
without rewriting controller history. Active live execution owns its own cleanup;
its lease keeper stops stale work without racing attached output capture.

For RUNNING work absent from a successfully inspected engine, the worker sends
`POST /v1/workers/{worker_id}/attempts/{attempt_id}/missing` with the observed job,
engine and lease deadline. The controller authenticates assignment ownership and
rechecks RUNNING, allocation, live lease and unchanged deadline under the existing
worker → job → attempt locks. Concurrent renewal/start/completion causes conflict
instead of trusting a stale absence report. LOST/WORKLOAD_MISSING, allocation
release, and retry/exhaustion commit atomically. LEASED image preparation and live
cleanup/result reporting are not inferred missing. If the live executor itself
observes an engine 404 after launch, it uses this same missing-workload transition
and stops renewal rather than submitting a generic failure. Unconfirmed reports
fall back to lease recovery, never assumed release.

Heartbeats carry at most 128 cached, ownership-verified active attempt IDs. These
are observational, not persisted authority or a substitute for a complete engine
scan. Discovery has count/response-size/time bounds; failed or oversized scans
block claims. Phase 8 added no database fields.
Requester attempt reads remain local-MVP APIs, unsuitable for public exposure
without requester authentication.

PAUSED/DRAINING intent is unchanged. `stop-all` still cancels live execution before
controller reporting, and additionally cleans this worker's explicitly labeled
local containers without controller access. It does not adopt orphan results or
claim a reservation was released: an orphan with no live executor is resolved
server-side by lease recovery. Unavailable engines cannot guarantee local reclaim.
Legacy containers without a worker label still require ownership verification.
Hard-death/partition overlap remains possible until cleanup: execution is at least
once. There is no exactly-once guarantee or result outbox. Phase 9 instrumentation is described below.

### Reconciliation validation

Stop normal controller/worker processes yourself, keep PostgreSQL running, and
use an idle local lab (no queued jobs or allocations):

```bash
make dev-db-up COMPOSE=podman-compose
make dev-migrate
make examples-build-podman   # explicit, only if images are missing
make test-reconciliation
```

The suite owns/restarts its controller and refuses occupied ports or active work;
it never resets data, installs dependencies, or builds/pulls images. Use
`python -m local_test.reconciliation --engine podman` (or `docker`) for explicit
engine selection. The optional Crostini `NETAVARK_FW=iptables` workaround remains
host-specific, not a global default. Localhost-only controller/DB guards remain.

Checks cover real worker SIGKILL/startup orphan cleanup and retry, valid matching
containers, external removal/missing workloads, terminal and unknown leftovers,
wrong-worker/missing-token/stale-snapshot rejection, idempotency, reconnect cleanup,
and preservation of an unrelated restricted container. Direct engine/API fixtures
are identified in output; they are not described as executed requester results.
Workloads run sequentially apart from the tiny ownership fixture. Fixture cleanup
uses its own explicit label; production cleanup assertions happen first.

Results and `.meshcompute-lab/reconciliation-workers.json` credentials are retained
with the existing 0700/0600 protections. Inspect `make dev-state`; rerun only when
idle. Any reset remains explicit (`make dev-reset YES=1`) after inspecting what it
will remove. The suite stops only its own child processes and test containers.
For manual shutdown use Ctrl-C, then optionally `make dev-down COMPOSE=podman-compose`;
stopping services does not erase their volumes. Run `make test-scheduler YES=1`
only in an explicitly disposable lab, and run `make test-execution`,
`make test-recovery`, and `make test-provider` separately with their existing setup.

## Phase 9: logs and metrics

Install the updated project dependencies in the development virtual environment.
The controller exposes Prometheus text at `GET /metrics` without requiring a
Prometheus server:

```bash
curl --fail http://127.0.0.1:8000/metrics
```

Like the other unauthenticated local-MVP read APIs, this endpoint belongs on
localhost; do not expose it to the internet. `/health` stays independent and
lightweight. A failed metrics database query returns 503 without collecting
metrics from `/health`.

Current-state gauges come from PostgreSQL aggregates on every scrape. There are
two aggregate queries in one repeatable-read snapshot, each with a two-second
statement timeout. Result cardinality is fixed; database work still grows with
table size and should be profiled before a large deployment. Scrapes never fetch
all ORM rows or change scheduling state.

| Metric family (all prefixed `meshcompute_`) | Meaning |
| --- | --- |
| `workers`, `worker_heartbeat_age_seconds` | Count and maximum heartbeat age by effective state, including staleness; age is zero for workers without a heartbeat |
| `worker_cpu_{contributed,reserved,allocatable}` | Aggregate logical CPUs by effective state |
| `worker_memory_{contributed,reserved,allocatable}_bytes` | Aggregate bytes by effective state |
| `jobs` | Current job counts by persisted state |
| `jobs_submitted_total`, `jobs_completed_total` | Committed submissions/terminal transitions |
| `job_queue_duration_seconds` | Creation to first committed assignment, once per job; excludes later retry queue waits |
| `job_total_duration_seconds` | Creation to terminal job recording, including retry time |
| `attempts_total`, `attempts_started_total`, `attempt_runtime_seconds` | Terminal outcomes, first confirmed starts, start-report to terminal recording (includes cleanup/reporting latency) |
| `claim_requests_total`, `claim_assignments_total`, `claim_no_work_total`, `claim_duration_seconds` | Requests (including auth rejection), assignments, bounded broad no-work reasons, HTTP latency |
| `lease_renewals_total`, `lease_renewal_failures_total` | Committed renewals and rejected/failed renewal requests |
| `attempts_lost_total`, `recovery_runs_total`, `recovery_attempts_total`, `recovery_failures_total` | LOST reasons, scans, recovered requeued/exhausted attempts and scan/transaction errors |
| `invariant_issues_total` | Missing allocation encountered by result/recovery handling; also emits a warning |
| `preemptions_total` | Committed PREEMPTED outcomes, requeued or exhausted |
| `reconciliation_runs_total`, `reconciliation_failures_total`, `reconciliation_duration_seconds`, `reconciliation_missing_workloads_total` | Controller snapshot requests/errors/latency and committed missing-workload outcomes |
| `container_executions_total`, `container_execution_seconds` | Controller-recorded container exits and start-report-to-result duration; pre-start failures are excluded |

Allocatable gauges sum each worker's contribution minus reservations, floored at
zero **per worker**. Capacity on PAUSED/OFFLINE workers is still displayed in that
state group; it is not schedulable capacity. Heartbeat freshness is independent
of attempt ownership leases.

Counters and histograms are process-local and reset when that process restarts.
Idempotent duplicate start/result requests do not increment transition counters.
They are operational signals, not an audit ledger: a crash just after commit can
miss an event observation. Gauges remain database-derived across restarts.
Multiple controller processes have separate counters but identical database
views: do not sum the current-state gauges across replicas.

### Worker-local observations

Worker-only image pulls and actual container launches cannot be inferred from
controller state. An optional worker scrape server binds **only 127.0.0.1**:

```bash
MESHCOMPUTE_WORKER_METRICS_PORT=9101 mesh-worker run
# While the worker process is alive, in another terminal:
curl --fail http://127.0.0.1:9101/metrics
```

The default is disabled. Choose a different port for each concurrent worker
process; an occupied/invalid port fails clearly. The listener closes on exit;
short work-once processes may finish between scrapes. Worker metrics include
`image_pull_total`, `image_pull_failures_total` (cached images excluded),
`container_executions_total` (confirmed launches), `container_execution_seconds`
(launch through cleanup), and local reconciliation runs/failures/duration,
confirmed orphan removals and missing-workload reports. Reconciliation retries
are included in the duration of one pass. Keep worker and controller targets
separate: similarly named counters describe different observation points.
No telemetry is sent to the controller and no provider-control protocol is added.
Local pause/resume/drain/resources/stop-all actions use structured logs.
Continuous workers record `meshcompute_worker_work_polls_total` by a bounded
outcome label. The retry and recovery log events show the worker identity and
the selected delay without logging response bodies.

A minimal optional Prometheus configuration (no Grafana/Compose dependency):

```yaml
scrape_configs:
  - job_name: meshcompute-controller
    static_configs:
      - targets: ['127.0.0.1:8000']
  - job_name: meshcompute-worker
    static_configs:
      - targets: ['127.0.0.1:9101']
```

Prometheus must run on the same host for these loopback addresses. Select the
appropriate `job` target in queries; do not combine controller recorded exits
with worker launch counts. Example questions:
`meshcompute_workers{state="HEALTHY"}`, `meshcompute_jobs{state="QUEUED"}`,
`sum(rate(meshcompute_attempts_lost_total[5m]))`, and histogram queries against
`meshcompute_job_queue_duration_seconds_bucket`.

### Logging and cardinality

Console logs use stable event names plus quoted `key=value` context. Set
`MESHCOMPUTE_LOG_FORMAT=json` for JSON lines and `MESHCOMPUTE_LOG_LEVEL=DEBUG`
for routine heartbeat/renewal details. Major transitions are INFO; lease loss,
reconciliation failure and invariant problems are warnings. Relevant context
includes worker/job/attempt IDs, attempt number, engine, state and failure reason.
IDs belong in logs, **never Prometheus labels**. Metric labels use only finite
states, engines and reason/outcome categories (plus histogram bucket boundaries).
Worker names, images, commands and arbitrary error strings are never labels.

Logs omit bearer tokens, credentials, raw request bodies, raw engine errors and
workload output. Uvicorn raw access logging is disabled; metrics use fixed route
templates. Inspect bounded workload output explicitly through the attempt API.
These are application lifecycle logs, not full HTTP tracing.

### Focused validation

```bash
make test-observability
```

As with `test-recovery`/`test-reconciliation`, start and migrate PostgreSQL first,
stop the lab controller and helper agents, and build example images explicitly.
This command owns its temporary controller, requires an idle localhost lab and a
real available engine, never resets data, and preserves results. It checks real
success/timeout/preemption, lease recovery using a test-only backdated deadline,
missing-workload API fixtures, real owned orphan cleanup/image pull failure,
Prometheus parsing, bounded labels, duplicate-result counter stability, logging
redaction and restart behavior. The normal execution suite retains its full
failure/security coverage. Use `make dev-state` afterward; restart `make dev-up`
when finished.

## Continuous worker validation

Run `mesh-worker run` from the registered Linux worker environment. It reuses
the one-shot execution pipeline and heartbeats throughout idle polling,
preparation, execution, cleanup and result reporting. Use a controller version
that supports the continuous worker's single-attempt claim guard. Set
`MESHCOMPUTE_WORKER_POLL_INTERVAL_SECONDS` (default 2) and
`MESHCOMPUTE_WORKER_MAX_POLL_BACKOFF_SECONDS` (default 30) to tune idle polling
and retries. The retry ceiling doubles on failure up to the configured cap.
Each sleep is chosen uniformly between half the current ceiling and that ceiling.
A confirmed poll or completed attempt resets the claim loop's backoff.

After a lost or invalid claim response, the worker reconciles before trying to
claim again. Its `single_attempt` flag also guards the PostgreSQL transaction
against a delayed request committing after the comparison. Result replay is
idempotent. If its outcome remains ambiguous, the worker waits for
reconciliation or lease recovery before taking another job. Use separate
registered identities for each running agent, including when testing on one host.

Run the focused regressions without a database or container engine:

```bash
make test-continuous-unit
```

On Linux, start and migrate the local PostgreSQL database. Stop the normal
controller and all other lab workers, and use an idle lab with no active
allocations or queued jobs. Build the examples for your engine before the suite.

```bash
make dev-db-up
make dev-migrate
make examples-build-podman
make test-continuous
# For Docker, build with make examples-build-docker and select the engine:
.venv/bin/python -m local_test.continuous --engine docker
```

The integration scenario manages its own controller and two real workers. It
checks independent execution, subsequent and late arrivals, an idle outage,
pause/drain/resume, contribution-based preemption, stop-all and SIGTERM cleanup.
It sends SIGKILL to an owned child and waits for real lease expiry before checking
the retry on the surviving worker. The suite preserves database history and
cleans up its own child processes and crash fixture. Inspect `make dev-state`
after the run. It stores the two test identities in the ignored
`.meshcompute-lab/continuous-workers.json`, which the explicit lab reset
clears along with database state.

## Phase 13 accounts and enrollment tests

Run `make test-accounts` with a local PostgreSQL database named
`meshcompute*` and permission to create a schema. The test creates a unique
schema, applies revision 0006, seeds an unowned worker and migrates to head.
It exercises the ASGI API, including concurrent token redemption, cross-account
denials, linking and revocation. It backdates a test lease to exercise recovery.
The schema is dropped at exit. No running controller or container engine is
needed for this check.

On Linux, build the matching fixtures and run the live variant with an unused
loopback port. Stop any other lab tests and helper agents first.

```bash
make examples-build-podman
MESHCOMPUTE_WORKER_CONTAINER_ENGINE=podman MESHCOMPUTE_LAB_URL=http://127.0.0.1:8006 make test-accounts-live
```

For Docker use `make examples-build-docker` and select `docker`. The live
variant also runs two enrolled workers, revokes one during a real job and
checks local container cleanup and stop-all. It waits for normal lease expiry
and verifies the retry completes on the second worker. CI runs this on each
Linux engine. Run `make test-service-unit` to check the native launcher.

## Phase 14 dashboard checks

Use the same disposable loopback PostgreSQL setup as `make test-accounts`.
That target now checks dashboard assets, cookie restrictions, stale account
IDs and concurrent password changes. The test schema migrates to head.

For a browser test, install Google Chrome and add Playwright to your test
environment. The application itself has no browser automation dependency.

```bash
.venv/bin/python -m pip install "playwright>=1.50,<2"
make test-dashboard
```

This runs the account checks, then starts a temporary loopback controller and
a headless Chrome session. It signs up, reloads, enrolls a simulated device,
waits for live telemetry, checks mobile revocation, changes the password and
signs out. The controller and browser exit before schema cleanup. The Linux
Docker CI job runs this check once per workflow.

To inspect the UI manually, follow the [controller setup](../README.md#run-locally)
and [dashboard guide](providers.md#provider-dashboard). Leave the tab visible,
pause a disposable enrolled worker locally, and check the difference between
usage and available capacity. Stop the controller briefly to see the stale
data notice. Restart it and confirm automatic reconnection.

## Phase 15 remote control checks

The existing test commands cover the new protocol. Use a disposable
loopback database as above. The account tests apply migration `0008`
inside their temporary schema.

| Command | Checks |
| --- | --- |
| `make test-continuous-unit` | Local limits across restart, local pause racing remote resume, stale responses and repeated requests |
| `make test-accounts` | Owner isolation, request validation, claim blocking, revocation, expiry, conflicting requests and matching acknowledgements |
| `make test-dashboard` | Chrome desktop and mobile controls, pending and applied states, stop confirmation, limit validation and local override |
| `make test-accounts-live` | Linux continuous agent, all five remote actions, live container cleanup, reservation release and retry |

The live test needs the same engine, images and free port as the
[enrollment test](#phase-13-accounts-and-enrollment-tests). It also checks
that revocation still permits local cleanup and eventual recovery elsewhere.

## Phase 10 Linux CI

The [CI workflow](../.github/workflows/ci.yml) runs on every push and
pull request. Each engine gets its own Ubuntu 24.04 runner, Python 3.14
environment and disposable PostgreSQL 17 database. A failure on one engine
leaves the other job running. Both jobs run the worker regressions, check the
example sources and migrations, require the selected engine's API and build
the OCI fixtures. The Podman job also runs the Podman-specific CLI checks.

To reproduce a failure on Linux, set `MESHCOMPUTE_WORKER_CONTAINER_ENGINE` to
`podman` or `docker`, build the matching images and run the failing Make target
from the workflow. Use a disposable local lab. The scheduler scenarios reset
the database and CI resets it again before `make test-execution`. Both use a
running controller. Stop that controller before running `make test-continuous`,
`make test-recovery`, `make test-provider`, `make test-reconciliation` or
`make test-observability`. Each starts its own controller on the loopback port
specified by `MESHCOMPUTE_LAB_URL`.

## Phase 11 worker hosts

These foreground examples use anonymous registration on a loopback lab
controller. For an owned device use [provider enrollment](providers.md)
and the [native launcher](installers.md).

Use a trusted Linux machine, Podman Machine or WSL2 distribution. The Linux
agent needs Python 3.12+, a working container API, cgroup v2 and the isolation
features used by the [execution checks](#phase-5-container-execution). The
host and Linux guest each need their own Python installation. Use a distinct
worker identity for each guest. The engine, its images, provider settings and
the metrics endpoint all live in Linux.

On Linux, install the project normally and run `mesh-worker doctor`. Continue
with [Linux registration](../README.md#register-and-start-a-linux-worker).
On a desktop, run the following commands from the checkout. An installed
`mesh-worker` and `python -m worker.main` provide the same CLI. The desktop
launcher itself uses only the Python standard library.

### macOS with Podman Machine

Choose a running machine from `podman machine list`. Replace the example name
below with yours. Start it with `podman machine start NAME` if it is stopped.
Use a machine with Python 3.12+, venv and an active rootless Podman socket.

```bash
export MESHCOMPUTE_WORKER_PODMAN_MACHINE=podman-machine-default
podman machine ssh "$MESHCOMPUTE_WORKER_PODMAN_MACHINE" python3 --version
python3 -m worker.main setup
python3 -m worker.main doctor
```

For a controller on this Mac, register against its local address and use
`host.containers.internal` from the machine. Verify guest connectivity before
passing a token. For a remote controller, use its trusted HTTPS URL from
both environments.

```bash
export MESHCOMPUTE_WORKER_CONTROLLER_URL=http://host.containers.internal:8000
podman machine ssh "$MESHCOMPUTE_WORKER_PODMAN_MACHINE" curl -fsS http://host.containers.internal:8000/health
registration=$(curl -fsS http://127.0.0.1:8000/v1/workers/register \
  -H 'Content-Type: application/json' -d '{"name":"mac-worker","agent_version":"0.1.0"}')
export MESHCOMPUTE_WORKER_ID=$(printf '%s' "$registration" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
export MESHCOMPUTE_WORKER_TOKEN=$(printf '%s' "$registration" | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
unset registration
export MESHCOMPUTE_WORKER_CPU_LIMIT=1
export MESHCOMPUTE_WORKER_MEMORY_LIMIT_MB=512
python3 -m worker.main run
```

### Windows with WSL2

Use PowerShell and an existing WSL2 distribution with a regular Linux user.
Check the VERSION column in `wsl.exe --list --verbose`. The launcher rejects
WSL1, unknown names and failed version checks before sending settings.
The commands below assume Ubuntu 24.04 with `python3-venv`, Podman and a
working user systemd session. You can also select `docker` with an accessible
Linux Docker Engine socket in the distribution.

```powershell
wsl.exe --list --verbose
$env:MESHCOMPUTE_WORKER_WSL_DISTRO = 'Ubuntu-24.04'
$env:MESHCOMPUTE_WORKER_CONTAINER_ENGINE = 'podman'
wsl.exe --distribution $env:MESHCOMPUTE_WORKER_WSL_DISTRO --exec python3 --version
wsl.exe --distribution $env:MESHCOMPUTE_WORKER_WSL_DISTRO --exec systemctl --user start podman.socket
py -3.14 -m worker.main setup
py -3.14 -m worker.main doctor
```

The example assumes the controller is reachable at loopback from both
Windows and Linux, for example when running the controller in the selected
distribution with localhost forwarding. Check both addresses first. With
default WSL networking, guest loopback usually cannot reach a Windows-hosted
controller. Use a reachable trusted controller address or
[WSL mirrored networking](https://learn.microsoft.com/en-us/windows/wsl/networking).
Keep development APIs on a trusted network.

```powershell
$hostUrl = 'http://127.0.0.1:8000'
$env:MESHCOMPUTE_WORKER_CONTROLLER_URL = 'http://127.0.0.1:8000'
Invoke-RestMethod "$hostUrl/health"
wsl.exe --distribution $env:MESHCOMPUTE_WORKER_WSL_DISTRO --exec curl -fsS "$env:MESHCOMPUTE_WORKER_CONTROLLER_URL/health"
$worker = Invoke-RestMethod -Method Post -Uri "$hostUrl/v1/workers/register" -ContentType 'application/json' -Body '{"name":"windows-worker","agent_version":"0.1.0"}'
$env:MESHCOMPUTE_WORKER_ID = $worker.id
$env:MESHCOMPUTE_WORKER_TOKEN = $worker.token
Remove-Variable worker
$env:MESHCOMPUTE_WORKER_CPU_LIMIT = '1'
$env:MESHCOMPUTE_WORKER_MEMORY_LIMIT_MB = '512'
py -3.14 -m worker.main run
```

### Guest setup and lifecycle

- Select the same guest and Linux user each time. Names may contain letters,
  digits, dots, dashes and underscores and must start with a letter or digit.
- `setup` copies the checkout's worker and common Python sources and build
  metadata into a temporary guest archive. It installs them with pip in
  `~/.local/share/meshcompute/venv`. The guest needs package index access.
  Stop the agent before repeating setup to deploy changed code. The launcher
  leaves VM creation, engine installation and service configuration to you.
- `doctor` needs no identity or controller. It reports Linux architecture,
  selected engine and API socket. If it fails, check the guest Python version,
  user and socket. A successful probe only establishes API availability.
- Set limits before the first command that uses an identity. Later changes
  use `resources`. Optional state and socket overrides are absolute Linux
  paths. Keep provider state on the guest filesystem with owner-only permissions.
- For local controls in another terminal, set the same target, worker ID,
  engine and path overrides. Leave the token unset. A controller outage
  does not prevent cleanup, but the guest and its engine must be available.
  Use `status` to check the current state. If the host transport fails, check
  the guest directly and confirm cleanup before registering another identity.
- Ctrl-C requests graceful shutdown. If the launcher disappears, the open
  guest input pipe closes and the agent requests the same cleanup. After
  an abrupt VM shutdown, restart the same agent for reconciliation. Clear
  the host token when finished with `unset MESHCOMPUTE_WORKER_TOKEN` or
  `Remove-Item Env:MESHCOMPUTE_WORKER_TOKEN` in PowerShell.

### Verify a desktop worker

Run `python -m unittest local_test.test_host` for the launcher regressions.
CI runs these on macOS, Windows and Linux. The desktop tests simulate the
guest commands. Use the following smoke check to validate an actual guest.

1. Choose an isolated test controller. Build the success and sleep images
   in the selected guest's image store using the matching
   `make examples-build-podman` or `make examples-build-docker` target from a
   Linux checkout, or build those Containerfiles directly with the same
   `localhost/meshcompute-<name>:dev` tags.
2. Start the host worker and confirm a healthy heartbeat at `GET /v1/workers`.
   Run `mesh-worker pause` in another terminal, submit a
   [container job](api.md#post-v1jobs) using the success image and check
   that it stays queued. Resume and verify success and zero reservations.
3. Run a sleep job with one allowed attempt. Use `drain` and verify the job
   completes while subsequent work waits. Resume and start another sleep job.
4. Stop the test controller and run `stop-all` from the host. Check for
   `PAUSED` and no owned workload in the guest. Press Ctrl-C in the agent
   terminal. Restart the controller and verify eventual lease recovery.
   Resume explicitly before testing further jobs.

## Phase 16 execution profiles

Upgrade to migration `0009` before deploying profile-aware agents. Run
`make test-profiles` on the loopback lab and `make test-dashboard` with
Chrome and Playwright. The [optional Linux tests](../local_test/README.md#execution-profiles)
and [paired benchmark](../local_test/README.md#sandbox-benchmark) require a
separately configured rootless engine. See the [runbook](architecture/operations.md#optional-gvisor)
for installation, compatibility and diagnostic limits.
