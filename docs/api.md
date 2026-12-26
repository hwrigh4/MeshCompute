# MeshCompute API Reference

This document summarizes the current controller HTTP API. The controller also exposes FastAPI-generated interactive documentation at `/docs` and the machine-readable OpenAPI schema at `/openapi.json`.

> Security note: requester-facing job/attempt read APIs are still local-MVP interfaces and are not authenticated. Worker mutation APIs require a worker bearer token. Keep the controller on a trusted network or localhost unless additional authentication/TLS is provided.

## Conventions

- Base URL in local development: `http://127.0.0.1:8000`
- JSON request/response bodies unless noted otherwise.
- Worker-authenticated endpoints use:
  `Authorization: Bearer <worker-token>`
- UUIDs are represented as strings.
- Timestamps are ISO 8601 datetimes.
- Validation failures return HTTP 422.
- Unknown resources generally return HTTP 404.
- State conflicts generally return HTTP 409.

## Health and metrics

### GET /health

Checks controller database connectivity.

Response:

```json
{"status":"ok"}
```

Returns HTTP 503 if PostgreSQL is unavailable.

### GET /metrics

Prometheus-compatible controller metrics.

The endpoint includes current worker/resource and job gauges plus scheduler, attempt, execution, lease, recovery, preemption, and reconciliation counters/histograms.

The response is Prometheus text format, not JSON.

## Provider accounts and enrollment

Base path `/v1/providers`. API clients register and log in, then send
`Authorization: Bearer <session-token>` on authenticated requests.
A worker credential or enrollment token cannot authorize these requests.
Successful responses use `Cache-Control: no-store`. Keep credentials out of
URLs and logs. See [provider setup](providers.md) for command examples.

| Method and path | Behavior |
| --- | --- |
| `POST /register` | JSON `username` and `password`. Returns 201 with `id`, normalized `username` and `created_at`. Duplicate names return 409. |
| `POST /login` | Same fields. Returns 200 with `token` and `expires_at` for a 12-hour session. Invalid credentials return 401. |
| `POST /browser-session` | Same fields and lifetime as login. Returns 204 and sets an HTTP-only session cookie. |
| `GET /browser-session` | Returns the account for the current dashboard cookie or JSON `null` when signed out. |
| `GET /me` | Returns the current account's public fields. |
| `POST /logout` | Invalidate this session and return 204. |
| `POST /password` | Requires a session and JSON `current_password` and `new_password`. A successful change ends all sessions and returns 204. Wrong current password returns 403. Invalid or unchanged password returns 422. |
| `POST /enrollments` | No body. Returns 201 with `id`, `token` and `expires_at`. Tokens work once, for 10 minutes. |
| `GET /enrollments` | Pending, unexpired IDs and expiry times. Token values are never repeated. |
| `DELETE /enrollments/{id}` | Cancel an unused grant and return 204. Missing or foreign grants return 404. |
| `GET /devices` | List only the current provider's workers, including revoked identities. |
| `GET /devices/{id}` | Worker status, resources and capabilities plus `enrolled_at`, `revoked_at`, `control` and `last_control`. |
| `POST /devices/{id}/controls` | Request a change for one owned worker. HTTP 202 returns the pending request. |
| `POST /devices/{id}/revoke` | Permanently invalidate the worker bearer. Returns the device in state `REVOKED`. Repeats preserve the original timestamp. |

Usernames are case insensitive and match `[A-Za-z0-9][A-Za-z0-9_.-]{2,63}`.
Passwords are 15–256 characters. Validation errors return 422. A busy password
hasher returns 429. Device reads and revocation return 404 for missing or
foreign IDs. Both lists support `limit` (1–1000, default 100) and nonnegative
`offset` (default 0).

### Dashboard requests

`GET /` and `GET /dashboard` serve the same console. It uses
`X-MeshCompute-Dashboard: 1` on same-origin fetches. Browser-session
requests and requests using the cookie require HTTPS or HTTP on
`127.0.0.1`, `localhost` or `[::1]`. Writes must include a matching
`Origin`. A conflicting origin or fetch site is rejected with 403.

The `meshcompute_provider` cookie is scoped to `/v1/providers`, HTTP-only,
SameSite Strict and Secure on HTTPS. After reading `GET /browser-session`,
the console includes the returned account ID in `X-MeshCompute-Provider`
on authenticated calls. A missing or mismatched ID returns 401 so a stale
tab cannot act on a different account. Explicit Authorization takes
precedence over a cookie. Logout and password changes clear the caller's
cookie when using browser authentication.

### POST /v1/providers/devices/{id}/controls

Use a provider session. Read the device first. A non-null `control` contains
an opaque UUID `version`, a boolean `local_hold` and the allowed maximums
`cpu_limit` and `memory_limit_mb`. Send the version from that view. For
`pause`, `resume`, `drain` and `stop-all` send only `version` and `action`.
For `resources`, include both numeric limits.

For `profiles`, send the replacement set as an array. An empty array disables
new assignments. The requested set must be a subset of the current
`control.local_profiles`. Older agents omit this ceiling and cannot receive
profile changes. A profile can be permitted while unavailable. Only effective
profiles qualify for scheduling. Changes use the same delivery and acknowledgement
states below and leave running jobs alone.

```json
{
  "version": "f9ceebeb-4b24-491c-9871-6133cc9a6b7f",
  "action": "profiles",
  "profiles": ["sandboxed"]
}
```

An example resource change follows.

```json
{
  "version": "f9ceebeb-4b24-491c-9871-6133cc9a6b7f",
  "action": "resources",
  "cpu": 1.5,
  "memory_mb": 2048
}
```

CPU must be finite and nonnegative. Memory must be a nonnegative integer
in MiB. A local hold blocks remote pause, drain and resume. A missing or
foreign device returns 404. Invalid payloads return 422. HTTP 409 means
the version changed, another request is in progress, local policy forbids
the change, or the device is unavailable, unsupported or revoked.

HTTP 202 returns the request with `id`, `requested_at`, `expires_at` and
`status`. Read `last_control` in the device list or detail and match its
`id`. Only the latest request is retained. Never auto-retry a lost response.

| Status | Meaning |
| --- | --- |
| `PENDING` | Waiting for a compatible heartbeat for up to 30 seconds. |
| `SENT` | Issued once in a heartbeat response. The acknowledgement deadline is 90 seconds from issue. |
| `APPLIED` | Worker confirmed the change. Stop-all also requires local cleanup confirmation. |
| `REJECTED` | Policy, worker state or availability changed before application. |
| `FAILED` | Worker could not finish the action. Check the device for partial effects. |
| `EXPIRED` | The delivery deadline passed without dispatch. |
| `UNCONFIRMED` | Dispatch occurred but the result is unknown. A late matching result can still update the latest record. |

### POST /v1/workers/enroll

Send the **enrollment token** as the bearer. Use the name and agent version
body shown below. HTTP 201 returns a worker UUID and its own bearer token once.
The server derives the owner from the grant. Grant consumption and worker
creation commit atomically. A replay, expired grant or invalid token returns
401. Check the inventory after an ambiguous response.

### POST /v1/workers/{worker_id}/link

Send the existing **worker bearer** and the grant in
`X-MeshCompute-Enrollment`, with no request body. HTTP 200 returns the existing
identity without secrets. A worker that already has an owner returns 409.
Both credentials must be valid. The worker UUID and bearer remain unchanged.

Revocation makes every authenticated worker operation return 401, including
renewal and result replay. Active allocations remain until ordinary recovery.
Provider account access does not authorize worker operations.

## Unowned development workers

### POST /v1/workers/register

Registers an unowned lab worker. Both this route and `GET /v1/workers` return
403 unless `MESHCOMPUTE_ALLOW_UNOWNED_WORKERS=true` is set on the controller.
The loopback `make dev-controller` and `make dev-up` targets enable lab mode.

Request:

```json
{
  "name": "worker-a",
  "agent_version": "0.1.0"
}
```

Response: HTTP 201.

The response contains the worker UUID and a one-time bearer token. The plaintext token is not persisted by the controller and is not returned by later worker-list endpoints.

### GET /v1/workers

Lists only unowned workers. Use provider inventory for enrolled devices.

Query parameters:

- `limit`: 1–1000, default 100
- `offset`: non-negative integer, default 0

Each worker includes identity/state plus the latest resource, telemetry, executor, and container-engine information when a heartbeat has been received.

Controller responses derive reserved/allocatable resources from the allocation ledger.

## Worker operations

### POST /v1/workers/{worker_id}/heartbeat

Worker-authenticated.

Updates heartbeat, provider participation state, resource contribution, telemetry, executor capability, engine availability, and bounded active-attempt observations.

Representative request:

```json
{
  "agent_version": "0.1.0",
  "state": "HEALTHY",
  "cpu_architecture": "x86_64",
  "resources": {
    "cpu_physical": 8,
    "cpu_physical_cores": 4,
    "cpu_contributed": 4,
    "cpu_reserved": 0,
    "cpu_allocatable": 4,
    "memory_physical_mb": 16384,
    "memory_contributed_mb": 8192,
    "memory_reserved_mb": 0,
    "memory_allocatable_mb": 8192
  },
  "telemetry": {
    "cpu_usage_percent": 10,
    "load_1m": 0.5,
    "memory_available_mb": 12000
  },
  "executors": {
    "container": true
  },
  "container_engines": {
    "podman": true,
    "docker": false
  },
  "execution_profiles": {
    "engine": "podman",
    "rootless": true,
    "supported": ["standard"],
    "permitted": ["standard", "sandboxed"],
    "effective": ["standard"],
    "diagnostics": {"sandboxed": "Podman has no executable runsc runtime."}
  },
  "active_attempt_ids": []
}
```

The optional `execution_profiles` object appears on worker and device views.
Its arrays are sets. Effective must equal supported intersected with permitted.
If a control ceiling is present, permitted must stay within it. The reported
engine must be usable for supported profiles. Podman must be rootless and
Docker may only advertise standard. Engine and rootless may be unknown when
unavailable. An omitted report replaces any earlier report with legacy
standard-only eligibility, still subject to health, engine and resource checks.

Worker-reported reserved fields are not the controller allocation authority.

An enrolled continuous worker can include `control` with its local maximums,
hold and version. The version changes on restart and local settings changes.
The response includes nullable `control_request`. For a matching `SENT`
request the worker checks its local policy and revision under lock, then
reports `control_result` with that request's `id` and `status` of `APPLIED`,
`REJECTED` or `FAILED` on a subsequent heartbeat. An unmatched result is
ignored. Omitting `control` disables new requests. A heartbeat never renews
an attempt lease.

### POST /v1/workers/{worker_id}/claim

Worker-authenticated.

Requests one compatible queued job for the worker.

Scheduling remains controller-owned. The optional JSON body
`{"single_attempt": true}` requires the worker to have no active attempt.
Continuous workers use this guard. The controller checks it inside the same
transaction and worker row lock used for allocation. An empty or omitted body
keeps the resource-based claim behavior.

Add `"execution_profiles": ["standard", "sandboxed"]` to indicate which
assignments the claiming process accepts. The scheduler intersects this with
the last heartbeat's effective set before ordering and locking jobs. Omission
allows standard only, even on an identity with sandbox capability. An empty
set gives HTTP 204.

Returns:

- HTTP 200 with a `WorkAssignment`
- HTTP 204 when no work is available, a control is pending or sent, the worker is ineligible, or the
  single-attempt guard finds existing work

Representative response:

```json
{
  "attempt_id": "00000000-0000-0000-0000-000000000000",
  "job_id": "00000000-0000-0000-0000-000000000000",
  "runtime": "container",
  "execution_profile": "standard",
  "image": "localhost/meshcompute-success:dev",
  "command": ["python", "/app/main.py"],
  "resources": {
    "cpu": 0.5,
    "memory_mb": 128
  },
  "timeout_seconds": 60,
  "lease_expires_at": "2026-10-06T17:00:30Z",
  "lease_duration_seconds": 30,
  "renew_after_seconds": 10
}
```

A successful claim atomically creates a LEASED attempt and resource allocation and moves the job to RUNNING.

## Jobs

### POST /v1/jobs

Submits a container job.

Request:

```json
{
  "name": "monte-carlo",
  "runtime": "container",
  "execution_profile": "sandboxed",
  "image": "localhost/meshcompute-monte-carlo:dev",
  "command": ["python", "/app/main.py"],
  "resources": {
    "cpu": 0.5,
    "memory_mb": 128
  },
  "timeout_seconds": 60,
  "max_attempts": 3
}
```

Response: HTTP 201 with a `JobView`.

The only runtime is `container`. `execution_profile` defaults to `standard` in
the trusted lab. `sandboxed` requires gVisor on every attempt. Unsupported names,
engine choices, binary paths and runtime flags are rejected with HTTP 422.
Job views and assignments include the resolved requirement. CPU and memory
are total cgroup limits including sandbox overhead.

### GET /v1/jobs

Lists jobs ordered by creation time and ID.

Query parameters:

- `limit`: 1–1000, default 100
- `offset`: non-negative integer, default 0

### GET /v1/jobs/{job_id}

Returns one job.

### POST /v1/jobs/{job_id}/cancel

Cancels a QUEUED job.

Behavior:

- QUEUED -> CANCELLED
- repeated cancellation is idempotent
- non-QUEUED jobs return HTTP 409
- unknown job returns HTTP 404

Running-job cancellation is not currently a requester feature.

## Attempts

### GET /v1/attempts/{attempt_id}

Returns attempt state and execution result metadata.

Representative fields:

- `id`
- `job_id`
- `worker_id`
- `attempt_number`
- `state`
- `requested_profile`, nullable `actual_profile`, `container_engine` and `oci_runtime`
- `created_at`
- `started_at`
- `completed_at`
- `lease_expires_at`
- `exit_code`
- `failure_reason`
- bounded stdout/stderr tails
- truncation flags

Attempt states currently include:

- LEASED
- RUNNING
- SUCCEEDED
- FAILED
- TIMED_OUT
- LOST
- PREEMPTED

## Worker attempt lifecycle

All endpoints below are worker-authenticated and validate that the attempt belongs to the authenticated worker.

### POST /v1/workers/{worker_id}/attempts/{attempt_id}/start

Marks a live LEASED attempt RUNNING.

Request:

```json
{
  "container_engine": "podman",
  "actual_profile": "sandboxed",
  "oci_runtime": "runsc"
}
```

The worker reports the verified configuration just before asking the engine
to start. This records selection even if the engine subsequently fails.
`actual_profile` defaults to standard for old clients. Standard starts may
report `crun`, `runc`, or omit runtime evidence. Sandboxed starts must report
Podman and `runsc`. Mismatched requirements or conflicting replays return
409. Identical replays are idempotent. Unstarted preparation failures and
pre-migration attempts have no inferred runtime evidence.

Expired leases cannot be started.

### POST /v1/workers/{worker_id}/attempts/{attempt_id}/renew

Renews a live LEASED or RUNNING attempt lease.

Response:

```json
{
  "attempt_id": "00000000-0000-0000-0000-000000000000",
  "lease_expires_at": "2026-10-06T17:00:40Z",
  "lease_duration_seconds": 30,
  "renew_after_seconds": 10
}
```

Expired, LOST, or terminal attempts cannot renew.

### POST /v1/workers/{worker_id}/attempts/{attempt_id}/result

Records a terminal worker result.

Accepted worker-reported states:

- SUCCEEDED
- FAILED
- TIMED_OUT
- PREEMPTED

Representative success:

```json
{
  "state": "SUCCEEDED",
  "container_engine": "podman",
  "exit_code": 0,
  "failure_reason": null,
  "stdout_tail": "done\n",
  "stderr_tail": "",
  "stdout_truncated": false,
  "stderr_truncated": false
}
```

Representative provider preemption:

```json
{
  "state": "PREEMPTED",
  "container_engine": "podman",
  "exit_code": null,
  "failure_reason": "PROVIDER_PREEMPTED",
  "stdout_tail": "",
  "stderr_tail": "",
  "stdout_truncated": false,
  "stderr_truncated": false
}
```

Terminal reporting atomically updates attempt/job state and releases the allocation.

Identical terminal reports are idempotent. Conflicting terminal reports return HTTP 409.

LOST is controller-generated and cannot be submitted by workers.

## Reconciliation

### POST /v1/workers/{worker_id}/reconcile

Worker-authenticated.

Compares a bounded set of locally discovered attempt IDs with controller-known attempts for that worker.

Request:

```json
{
  "attempt_ids": [
    "00000000-0000-0000-0000-000000000000"
  ]
}
```

Response includes worker-owned controller attempts, lease/context information, an `active` flag, and unknown IDs.

Unknown and foreign IDs intentionally receive equivalent treatment so the endpoint does not disclose another worker's attempt data.

### POST /v1/workers/{worker_id}/attempts/{attempt_id}/missing

Worker-authenticated.

Reports that a previously RUNNING workload is absent from a successfully inspected local engine.

Request:

```json
{
  "job_id": "00000000-0000-0000-0000-000000000000",
  "container_engine": "podman",
  "lease_expires_at": "2026-10-06T17:00:40Z"
}
```

The controller re-checks assignment ownership, RUNNING state, allocation, live lease, engine, job ID, and the observed lease deadline under row locks.

If the snapshot is still current, the attempt becomes:

```text
LOST / WORKLOAD_MISSING
```

The allocation is released and normal retry/max-attempt policy is applied atomically.

A stale reconciliation snapshot returns HTTP 409 rather than incorrectly declaring work missing.

## Important state semantics

### Job states

- `QUEUED`: waiting for assignment
- `RUNNING`: assigned to an active attempt
- `SUCCEEDED`: completed successfully
- `FAILED`: terminal unsuccessful job
- `CANCELLED`: requester cancelled before assignment

### Retryable attempt outcomes

Currently retryable:

- `LOST`
- `PREEMPTED`

Normal FAILED and TIMED_OUT outcomes are terminal for the job.

`max_attempts` limits the total number of attempts.

## Generated schema

FastAPI remains the authoritative executable schema.

With the controller running:

```bash
# Interactive Swagger UI
open http://127.0.0.1:8000/docs

# Raw OpenAPI JSON
curl --fail http://127.0.0.1:8000/openapi.json

# Prometheus metrics
curl --fail http://127.0.0.1:8000/metrics
```

When this document and generated OpenAPI disagree, treat the running application's OpenAPI schema and implementation as authoritative and update this document.
