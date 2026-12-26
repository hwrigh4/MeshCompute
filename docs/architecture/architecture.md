# MeshCompute Architecture Guide

The companion PDF records the Phase 8 snapshot at `f77645a`. This Markdown
guide includes continuous execution, observability, desktop hosts, native
background services, provider ownership and Phase 16 execution profiles.

## 1. Purpose and scope

MeshCompute coordinates non-sensitive Linux container workloads on provider-owned Linux, macOS and Windows machines. A central controller records jobs, assigns temporary execution leases, and accounts for contributed CPU and memory. Workers initiate all controller communication and execute workloads through local Podman or Docker APIs.

Providers retain control over the resources they contribute. Leases, bounded retries, and reconciliation let the local compute MVP recover work across workers.

`PROJECT.md` remains the product and architecture source of truth. The companion Operations Runbook covers commands and incident handling.

## 2. Components and communication

```mermaid
flowchart TD
    R[Requester or operator] -->|HTTP job API| C[FastAPI controller]
    B[Provider browser] -->|Same-origin dashboard and provider API| C
    C -->|SQLAlchemy transactions| D[(PostgreSQL)]
    M[macOS CLI] -->|Podman Machine SSH| W
    N[Windows CLI] -->|WSL2| W
    W[Linux worker agent] -->|Outbound HTTP: heartbeat, claim, result| C
    P[Local provider controls] -->|Local settings and IPC| W
    W -->|Unix socket API| E[Podman or Docker]
    E -->|standard| O[crun or runc]
    E -->|sandboxed via Libpod only| G[Verified runsc]
    O --> J[Restricted workload]
    G --> J
    E -->|Pull missing image| I[Image registry]
```

| Component | Responsibility | Main source |
| --- | --- | --- |
| FastAPI controller | Worker/job APIs, authenticated attempt mutations, recovery task | `controller/main.py`, `controller/api/` |
| Provider dashboard | Login, private inventory, monitoring, control requests and credential management | `controller/dashboard.html`, `controller/dashboard/` |
| Claim scheduler | Select the oldest fitting queued job and reserve resources atomically | `controller/scheduler/` |
| PostgreSQL | Durable job/attempt state, worker identities, reservation ledger, lease deadlines | `controller/models/` |
| Host CLI | Select the Linux environment, pass command settings and supervise the guest | `worker/main.py`, `worker/host.py`, `worker/guest.py` |
| Background service | Enroll a provider, store the credential, supervise login startup and route local controls | `worker/service/`, `installers/` |
| Worker agent | Reconcile, heartbeat, claim, renew, execute and report | `worker/agent/` |
| Container executor | Engine selection, image acquisition, isolation policy, output and cleanup | `worker/executors/` |
| Provider controls | Local settings and reclaim, with optional requests on outbound heartbeats | `worker/preemption/control.py`, `worker/agent/controls.py`, `controller/services/controls.py` |
| Local lab | Repeatable runtime, assignment, execution and recovery checks | `local_test/`, `Makefile` |

The controller does not push commands to workers or connect to their container engines. Workers do not access PostgreSQL. Workload network access is disabled, but the host engine can contact a registry to acquire an image. No message broker, object store, Kubernetes cluster, or peer-to-peer discovery service is present.

The local Compose file runs PostgreSQL 17 only. The controller runs as a Uvicorn process and workers run as Python processes. Default database and controller listeners are on loopback. This layout can represent multiple logical worker identities on one lab host; it does not prove those identities have separate physical capacity.

### Worker hosts

Linux invokes the agent directly. The macOS and Windows launchers run a fixed
command as the selected guest user. A private stdin pipe carries arguments
and an allowlist of settings. Local controls omit the bearer token. Closing
the pipe or interrupting the host CLI tells a live guest agent to follow its
normal shutdown path. If the guest disappears, lease expiry and startup
reconciliation still handle interrupted work.

The Linux environment owns the execution lock, provider settings, engine
socket, container cleanup and loopback metrics listener. Use the same guest,
Linux account and state directory for every command for that identity.
Controls work without a controller connection while the guest is reachable.
The agent reports Linux-visible resources and CPU architecture. VM sizing
and other activity on the desktop can affect the resources available to it.
See [worker host setup](../development.md#phase-11-worker-hosts).

### Background services

Each provider can enroll one service per OS user. The package supplies a
launcher. Enrollment creates a private copy, a configuration without the token
and an OS-managed login entry. The login manager runs the launcher under the
provider's identity so it can reach the same rootless socket or desktop guest.
The launcher retrieves the credential only for the running agent. Native Linux
uses a dedicated virtual environment and the same private stdin protocol as the
desktop guests. Every platform shares the existing claim and lease lifecycle.

Stopping disables login startup. The supervisor signals the agent to finish
local cleanup and waits for its process lock to be released. Provider commands
remain available separately. Local uninstall removes the service credential
and leaves the controller's worker history intact. See the
[installer guide](../installers.md) for storage, service and platform details.

## 3. Ownership and resource accounting

### Provider identity

A provider account owns zero or more devices. Each enrolled worker row has a
single owner and retains its UUID through linking and revocation. Provider
identity is independent of job submission and of a worker's attempt lease.

The controller stores salted scrypt password hashes using the
[OWASP 32 MiB profile](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html#scrypt)
and limits concurrent password calculations per process. Sessions, enrollment
grants and worker bearers are separately generated 256-bit random values.
Only their SHA-256 digests are retained in PostgreSQL. Each credential type is
looked up only in its own table. The provider password and session stay out of
the worker runtime.

Enrollment locks a grant, validates expiry against PostgreSQL time after any
lock wait and consumes it in the ownership transaction. Linking also requires
the original worker bearer and an unowned worker row. The API scopes reads
and revocation to the authenticated provider.

Worker requests verify the bearer under the same worker row lock used by
revocation. A request that commits first retains its outcome. Once revocation
commits, the bearer digest is gone, effective health stays `REVOKED` and
contribution is zero. Active reservations remain visible until lease expiry.
An online worker cleans up on rejection. A disconnected agent still enforces
its local deadline. Standard recovery alone decides when to release capacity
and retry a lost attempt. Remote revocation cannot confirm physical cleanup.

### Browser access and monitoring

FastAPI serves the HTML, JavaScript, CSS and SVG files packaged with the
controller. The [dashboard](../providers.md#provider-dashboard) uses the
existing owner-scoped provider routes. A browser session uses the same
digest, expiry and logout checks as a CLI session. The browser receives
the secret in an HTTP-only cookie. Same-origin checks and a required custom
header guard cookie access. An account ID check fences stale tabs. The
browser never contacts workers, the database or the engine.

Password rotation locks the account before checking the session and current
password. It replaces the hash and deletes the account's sessions atomically.
Login holds a shared account lock through session issuance. A login using the
previous password therefore cannot issue a valid session after rotation.
Worker credentials, pending enrollment grants, reservations and leases keep
their independent lifetimes.

The visible tab polls paginated device and enrollment lists every five
seconds. Reads across pages are eventually consistent. A failed refresh
keeps the last complete display with a timestamp and uses bounded backoff.
Writes require an explicit user action and are never automatically replayed.
The chart keeps up to 15 minutes of samples in tab memory. Each reporting
worker identity with a heartbeat less than 15 seconds old contributes equally
to the mean. Offline and revoked identities contribute no telemetry. Only
healthy devices contribute to the overview capacity figures. The per-device
view retains outstanding reservations even after revocation.

### Remote provider requests

The authenticated owner submits a [versioned control request](../api.md#post-v1providersdevicesidcontrols).
The controller holds the same worker row lock used for heartbeats, claims
and revocation. It stores the latest request and advertised control policy
on that row. New claims wait while a request is pending or awaiting a
result. Existing leases, allocations and reported state remain independent.

Only an updated continuous worker using HTTPS or loopback advertises
support. Each running agent generates a fresh version when its local
revision changes. The controller dispatches a request once, on a matching
fresh heartbeat. The worker rejects a response older than five seconds
and rechecks the local revision under the provider state lock. A local
command in progress takes priority. Stop-all cleanup runs independently
of heartbeats and renewals. Only a matching worker result can confirm
success. An ambiguous delivery times out without automatic replay.

The worker persists the local contribution ceilings separately from any
remote reduction. Only a local command can release a local participation
hold or increase those ceilings. Remote changes use the existing local
preemption and cleanup paths. No inbound worker port is required.

### Assignment and capacity

Three authorities have different responsibilities: the provider controls actual local resources; PostgreSQL controls assignment and reservation records; a lease controls whether a worker may continue an attempt. Local container removal and controller allocation release are separate events.

For each resource, schedulable capacity is `max(0, contributed capacity - active reservations)`. Physical capacity limits the advertised contribution. CPU utilization and currently free memory are telemetry, not the scheduling ledger. A healthy worker can contribute zero capacity and receive no work.

Example: a host has 12 logical CPUs, contributes 8, and has 5 reserved. Its allocatable CPU is 3. If contribution drops to 4, the controller reports zero allocatable CPU until it releases the reservation. A continuous worker independently preempts its local workload if it exceeds the revised contribution.

Reservations use PostgreSQL `NUMERIC` CPU values and integer MiB memory. Job CPU requests and worker contributions are stored as floating-point values; claim code converts to decimal for reservation arithmetic and checks the float boundary again. Heartbeats never overwrite the reservation ledger.

### Execution profile negotiation

```mermaid
flowchart LR
    L[Local profile ceiling] --> P[Permitted intersection]
    R[Remote selection if present] --> P
    P --> A[Effective intersection]
    T[Linux capability check] --> A
    A --> H[Authenticated heartbeat]
    H --> C[Locked claim query]
    Q[Current claim profile set] --> C
    C --> V[Worker checks policy and OCI identity]
    V -->|Match| S[Start]
    V -->|Mismatch| F[Clean up without launch]
```

Migration `0009` stores the current profile report in worker JSONB, the
required profile on jobs and attempts, and nullable actual profile and OCI
runtime on attempts. Heartbeat and claim are independent compatibility gates.
An omitted report clears prior capability evidence. Older clients only qualify
for standard work. Remote changes use the same versioned mailbox and atomic
provider file as contribution limits. The agent checks permission again after
image acquisition, start reporting and final engine verification.

A sandbox reservation covers all charged execution, including the user-space
kernel, filesystem gofer and tmpfs pages. CPU quota, memory, zero additional
swap and 64 host tasks apply to that group. Adding a second sandbox allowance
would double-count those resources. The request is a ceiling, so an application
may need a larger request under runsc. Reserve additional host headroom by
setting provider contribution below machine capacity. The engine, monitoring
agent, image storage and OS can consume resources outside workload cgroups.

### Scheduling transaction

Each pull considers one worker. In `controller/scheduler/`, `eligibility.py`
checks that worker and builds an unordered SQL query. Add hard requirements
such as architecture compatibility to its predicates. `policy.py` orders the
eligible rows. `claims.py` owns the row locks, one-row limit and reservation
transaction, so a change in ordering leaves the safety checks in place.

1. Lock the requesting worker row and reload its current contribution and capabilities.
2. Require effective state `HEALTHY` and no pending or sent control request. A single-attempt claim also requires no active attempt.
3. Sum this worker's reservations in a fresh statement after taking the lock. This includes claims that committed during the lock wait.
4. Filter `QUEUED` jobs by available CPU and memory, usable runtime, and profiles supported and permitted on the heartbeat and present in the claim. Order by creation time then ID and select one row with `FOR UPDATE SKIP LOCKED`.
5. Create a numbered `LEASED` attempt, its allocation and a persisted lease deadline. Mark the job `RUNNING`.
6. Commit all assignment changes before returning the assignment.

Worker locking serializes that identity's concurrent claims and contribution updates. The job lock prevents concurrent assignment and serializes queued cancellation. Locked, oversized or incompatible earlier jobs can be skipped. CPU architecture is currently informational.

## 4. Persistence and public contracts

```mermaid
erDiagram
    JOBS ||--o{ JOB_ATTEMPTS : has
    PROVIDERS ||--o{ PROVIDER_SESSIONS : authenticates
    PROVIDERS ||--o{ DEVICE_ENROLLMENTS : issues
    PROVIDERS |o--o{ WORKERS : owns
    WORKERS ||--o{ JOB_ATTEMPTS : executes
    JOB_ATTEMPTS ||--o| WORKER_ALLOCATIONS : reserves
    WORKERS ||--o{ WORKER_ALLOCATIONS : accounts
```

| Entity | Important fields and invariants |
| --- | --- |
| `workers` | UUID, token hash, reported state, last heartbeat, physical/contributed resources, JSONB executor and engine capabilities, telemetry. Reserved amounts are derived from allocations. |
| `jobs` | Image, command array, runtime, execution profile, requested resources, timeout, maximum attempts, state and timestamps. Nullable `owner_id` is reserved for future identity and is not a client field. |
| `job_attempts` | Job/worker foreign keys, unique `(job_id, attempt_number)`, engine, lease deadline, outcome, timestamps and bounded output tails. Active attempts must have a lease deadline. |
| `worker_allocations` | Attempt ID is the primary key, allowing at most one allocation per attempt; worker foreign key and positive finite CPU/memory reservations. |

Capabilities live on `workers`. Apply Alembic migration `0009` before starting the controller.

The API uses JSON over HTTP. Define `W = /v1/workers/{worker_id}` and `A = W/attempts/{attempt_id}` for the table below.

| Route | Authorization and behavior |
| --- | --- |
| `/v1/providers/*` | Account creation, login, sessions, single-use grants, private device inventory, control requests and credential revocation. |
| `POST /v1/workers/enroll`, `POST W/link` | Enroll with a grant or link an unowned identity with both its worker credential and a grant. |
| `POST /v1/workers/register`, `GET /v1/workers` | Anonymous registration and listing of unowned identities in lab mode only. |
| `POST W/heartbeat` | Worker bearer token; updates reported state/resources/capabilities. Does not renew attempt leases. |
| `POST W/claim` | Worker bearer token; assignment or HTTP 204. Continuous workers send the optional single-attempt guard. |
| `POST W/reconcile` | Worker bearer token; bounded view of expected and supplied attempt IDs. |
| `POST A/start`, `A/renew`, `A/result`, `A/missing` | Worker bearer token plus assignment ownership and state checks. Results use one endpoint, not separate complete/fail/preempt endpoints. |
| `POST /v1/jobs`, `GET /v1/jobs`, `GET /v1/jobs/{id}` | Unauthenticated submission and inspection in the local MVP. |
| `POST /v1/jobs/{id}/cancel` | Cancels queued jobs; already-cancelled requests are idempotent; other states return 409. |
| `GET /v1/attempts/{id}` | Unauthenticated inspection, including result and output tails. |
| `GET /health` | Checks database connectivity; 200 or 503. Does not verify migrations. |
| `GET /metrics` | Exposes controller Prometheus metrics in the local MVP. |

OpenAPI is available at `/docs`. Heartbeats carry active attempt observations. Dedicated reconciliation performs the comparison with controller state.

## 5. Execution and state lifecycle

`mesh-worker run` keeps a heartbeat and reconciliation task alive while a single execution loop polls. Startup waits for reconciliation and a confirmed heartbeat. Each cycle checks local participation and reconciles before one claim. The loop waits for execution, cleanup and result reporting before requesting another job. Idle polls wait the configured interval. Transient errors use bounded exponential backoff with jitter. Authentication or protocol rejection stops the worker when it requires operator intervention.

`mesh-worker work-once` uses the same execution path and exits after at most one assignment. The no-argument command runs heartbeats and reconciliation, and `mesh-worker claim` is a reservation-only diagnostic. `run` and `work-once` share a local process lock keyed by host, user and worker identity. Assign distinct identities to agents on separate hosts.

```mermaid
sequenceDiagram
    participant W as Worker
    participant C as Controller
    participant D as PostgreSQL
    participant E as Container engine
    W->>C: Reconcile and heartbeat
    W->>C: Claim one assignment
    C->>D: Lock, reserve, create leased attempt
    D-->>C: Commit
    C-->>W: Assignment and lease timings
    W->>E: Ensure image, create, verify, attach output
    W->>C: Record attempt start
    W->>E: Start workload
    loop During preparation and execution
        W->>C: Renew lease; heartbeat separately
    end
    E-->>W: Exit and output
    W->>E: Confirm cleanup
    W->>C: Report terminal result
    C->>D: Update attempt/job and release allocation
```

The worker checks the configured Podman socket's [compatible API](https://github.com/containers/podman/blob/v4.9.3/pkg/api/handlers/compat/info.go#L117-L124) for `Rootless: true` during capability detection and again at selection. Missing, false or malformed values disqualify Podman. Automatic selection can fall back to Docker Engine. Explicit engine choices never fall back. Reconciliation and local cleanup retain access to previously owned workloads even when a socket no longer qualifies for new work.

For sandboxed work, automatic engine fallback is disabled. On the validation
guest, Podman 6.2.1 accepted compatible create with `HostConfig.Runtime=runsc`
but created a crun container. Compatible inspect returned `oci`. Native create
with `oci_runtime=runsc` correctly rejected the missing runtime. This differs
from [upstream compatible create](https://github.com/containers/podman/blob/main/pkg/api/handlers/compat/containers_create.go).
The adapter translates the fixed create policy into [Libpod fields](https://github.com/containers/podman/blob/main/pkg/specgen/specgen.go)
and checks [native OCIRuntime](https://docs.podman.io/en/latest/markdown/podman-container-inspect.1.html),
immutable ID and empty capability sets. Compatible policy inspection, attach,
start, wait, termination and ownership-checked deletion remain shared.
Only a successful local probe enables a sandbox capability. Neither an engine
runtime listing nor output supplied by a job establishes isolation.

The worker uses a cached image if present, otherwise requests a pull with a bounded deadline. It pins the local image ID for creation, rejects image-declared volumes, creates the container without starting it, verifies restrictions, and attaches output before reporting start. The actual engine start follows the accepted start report. Thus job `RUNNING` means assigned, while even attempt `RUNNING` has a short pre-launch interval; neither timestamp is an independent measurement of application readiness.

```mermaid
stateDiagram-v2
    [*] --> QUEUED
    QUEUED --> RUNNING: Claim and reserve
    QUEUED --> CANCELLED: Requester cancellation
    RUNNING --> SUCCEEDED: Successful attempt
    RUNNING --> FAILED: Failure, timeout or retry exhaustion
    RUNNING --> QUEUED: LOST or PREEMPTED with attempts left
```

| Attempt outcome | Job outcome | Retry behavior |
| --- | --- | --- |
| `SUCCEEDED` | `SUCCEEDED` | None |
| `FAILED` | `FAILED` | Ordinary failures are terminal |
| `TIMED_OUT` | `FAILED` | No automatic retry |
| `PREEMPTED` | `QUEUED` or `FAILED` | Retry only while total attempts remain |
| `LOST` | `QUEUED` or `FAILED` | Retry only while total attempts remain |

An attempt begins `LEASED` and normally becomes `RUNNING`. Preparation failures or provider preemption may finish it while still leased. The `CANCELLED` attempt enum exists, but there is no implemented active requester-cancellation transition. `max_attempts` includes the initial execution.

Results and allocation deletion commit atomically. An identical terminal-result replay returns the recorded result; a conflicting replay returns 409. An expired active lease cannot start, renew, or accept a new result, even before recovery scans it.

If a claim response is lost, the worker has no assignment to execute. If start or result reporting is ambiguous after its bounded idempotent retries, the worker cleans up locally and leaves lease or reconciliation recovery to the controller. Both cases block a new claim until a fresh reconciliation confirms the identity is clear. If the worker cannot confirm local cleanup, it exits for inspection. A retry can execute the job elsewhere under the existing at-least-once model.

## 6. Leases, recovery and reconciliation

| Timing | Current value | Meaning |
| --- | --- | --- |
| Heartbeat cadence | 5 seconds | Worker communication and capability observation |
| Health freshness | Under 15 seconds | Fresh; reported participation/runtime state still applies |
| Stale heartbeat | 15 through 30 seconds | Effective `DEGRADED` |
| Offline heartbeat | More than 30 seconds | Effective `OFFLINE` |
| Attempt lease | 30 seconds | Temporary authority to execute |
| Renewal interval | 10 seconds | Normal renewal target |
| Recovery cadence | 5 seconds | Up to 100 expired candidates per scan; not a hard recovery SLA |
| Reconciliation cadence | 30 seconds | Also at startup, reconnect, and before claims |

Worker health and attempt ownership are independent. A heartbeat-only worker can remain healthy while a diagnostic claim expires. Effective health is derived at read/claim time; stale state need not be written back to the worker row.

Lease deadlines use PostgreSQL `clock_timestamp()` after transaction locks. The worker measures a conservative monotonic deadline from request-send time, so delayed responses do not add ownership time. Renewal failure beyond that deadline cancels local execution; stale success reports are suppressed.

The controller's lifespan task finds expired leased/running attempts, rechecks them under worker-to-job-to-attempt locks, marks them `LOST / LEASE_EXPIRED`, removes allocations, and applies retry limits in one transaction. Persisted deadlines survive controller restarts. Database contention and outages can delay recovery beyond the nominal scan interval.

Reconciliation compares controller expectations with bounded engine discovery. It scans labels for worker, job and attempt ownership and rechecks immutable container IDs before deletion. Failed scans are not treated as empty scans. A missing running workload is declared `LOST / WORKLOAD_MISSING` only after matching job, engine, allocation and exact lease context. Leased image preparation is not inferred missing.

Valid discovered workloads are not adopted or renewed. They block new claims until resolved. Stale attributable containers can be removed; unrelated containers and attached persistent volumes are preserved. Legacy containers without enough ownership evidence require manual inspection. Live executor cleanup is protected from competing reconciliation.

Execution has at-least-once semantics: a completed workload with an unrecorded result can run again, and a hard-dead worker can leave an orphan overlapping a retry elsewhere. Lease fencing protects controller state, not arbitrary external side effects. Workloads should tolerate duplicate execution; checkpointing and result verification are absent.

## 7. Local provider authority

Provider settings persist in a per-worker `provider.json`, with owner-only directory/file permissions and atomic replacement. They contain participation, contribution, profile authorization, sandbox evidence and a stop sequence. Credentials stay separate. A same-user Unix socket communicates with a live execution session. These mechanisms require no controller token for local commands.

Pause and drain block new work while admitted jobs finish. Resume allows claims when runtime health and capacity permit. In `run`, resource reductions preempt the active attempt if it no longer fits. `stop-all` publishes PAUSED and advances the stop sequence before inspecting live sessions. The worker checks this sequence on admission and before launch, and a concurrent resume waits for stop-all's local reclaim to finish.

SIGINT and SIGTERM stop the `run` loop and reclaim its active container. Local cleanup precedes any result reporting. If the controller accepts the preemption under a live lease, the attempt becomes `PREEMPTED`; otherwise reconciliation or lease expiry releases the allocation. `work-once` retains its existing `WORKER_INTERRUPTED` behavior for ordinary signals.

## 8. Security and workload boundaries

| Boundary | Implemented protection | Remaining limitation |
| --- | --- | --- |
| Worker to controller | Random bearer, credential revocation, private inventory and assignment ownership checks | No credential rotation, hardware attestation or requester accounts |
| Workload to host | UID/GID 65532, no privileged mode, all capabilities dropped, no-new-privileges, no host binds/devices/namespaces, read-only root | Standard containers share the host kernel. Experimental gVisor isolation provides no public multi-tenant safety guarantee. |
| Resource consumption | CPU quota, memory/swap policy, 64 PID limit, bounded tmpfs and timeout | Image acquisition/cache disk growth is not comprehensively quota-managed |
| Network | Workload network mode `none`; engine socket is not exposed inside workload | Host/engine still needs controller/registry connectivity |
| Output | 64 KiB UTF-8 tail per stream, truncation flags, engine logging disabled, 800 KiB attempt-body cap | No durable full logs or artifact storage |
| Requester confidentiality | Non-sensitive workload scope is explicit | Providers can inspect code, data, memory and output; results are not independently verified |

The writable workload locations `/tmp` and `/mesh/work` are each 16 MiB tmpfs with restrictive mount options; shared memory is configured to 16 MiB. Jobs cannot request arbitrary mounts or engine privileges. Commands are argument arrays; the platform does not implicitly invoke a shell. A requester may explicitly submit a shell executable inside the restricted container.

Use HTTPS outside localhost. Account signup, job submission, inspection,
cancellation and metrics still require a trusted network.

## 9. Design gaps and next decisions

| Intended design or future capability | Current snapshot | Consequence |
| --- | --- | --- |
| Preempt excess work after capacity reduction | `run` preempts its single attempt if it exceeds either limit | `work-once` preserves its legacy behavior after admission |
| Selectively cancel a provider attempt | No local `cancel <attempt-id>` action | `stop-all` is the implemented reclaim control |
| Requester cancellation | Queued jobs only | Active cancellation requires a new protocol/state path |
| Global best-fit placement | Oldest fitting job per pull | No fleet-wide packing optimization |
| Broad capability matching | Runtime and CPU/memory only | Architecture/platform compatibility is not enforced by scheduling |
| Multiple concurrent jobs per worker | One attempt per continuous agent | Concurrency requires admission, accounting and provider control design |
| Active-attempt heartbeat reconciliation | IDs are observations; separate reconcile endpoint performs comparison | Do not infer loss from heartbeat omission |
| Public/cloud operation | Local development topology | Authentication, deployment, backups, monitoring and operating policy remain future work |

## 10. Evidence and maintenance

Repository: [hwrigh4/MeshCompute](https://github.com/hwrigh4/MeshCompute). Source baseline: [f77645a](https://github.com/hwrigh4/MeshCompute/tree/f77645a5bc2ea6b5e456bd1b8bd99957db30d4a4).

The source manifest below identifies the reviewed implementation. Read paths at the pinned commit, rather than assuming a later default branch is identical.

| Topic | Source paths |
| --- | --- |
| Product constraints | `AGENTS.md`, `PROJECT.md` |
| API and persistence | `controller/api/`, `controller/models/`, `common/schemas/` |
| Scheduling and leases | `controller/scheduler/claims.py`, `controller/services/attempts.py`, `lease_policy.py`, `recovery.py`, `retry.py`, `worker/agent/leases.py` |
| Reconciliation | `controller/services/reconciliation.py`, `worker/agent/reconciliation.py`, `worker/agent/loop.py` |
| Execution and controls | `worker/main.py`, `worker/agent/claim.py`, `execution.py`, `worker/executors/`, `worker/preemption/control.py` |
| Local topology and checks | `docker-compose.yml`, `pyproject.toml`, `Makefile`, `local_test/README.md`, `docs/development.md` |

Update this document when routes, state transitions, reservation ownership, timing policy, runtime isolation or deployment topology change. Keep intended behavior and implemented behavior separately labeled.
