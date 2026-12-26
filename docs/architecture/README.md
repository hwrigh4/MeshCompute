# MeshCompute at a glance

The PDFs capture the [Phase 8 baseline](https://github.com/hwrigh4/MeshCompute/tree/f77645a5bc2ea6b5e456bd1b8bd99957db30d4a4). The Markdown guides cover changes through Phase 16.

MeshCompute runs non-sensitive container jobs on provider-owned Linux machines. Providers choose how much CPU and memory to contribute and can reclaim their resources. A central controller tracks assignments and retries interrupted work.

## Read more

| Document | Use it for | Download |
| --- | --- | --- |
| [Architecture guide](architecture.md) | Components, data model, job lifecycle, leases, security and design gaps | [PDF](pdf/MeshCompute-Architecture.pdf) |
| [Operations runbook](operations.md) | Setup, execution, provider controls, inspection, troubleshooting and testing | [PDF](pdf/MeshCompute-Operations.pdf) |

[`PROJECT.md`](../../PROJECT.md) defines the intended design.

## How it fits together

```mermaid
flowchart TB
    R["Requester: submits a job"]

    subgraph CP["Control plane — coordinates work"]
        C["Controller: API, scheduler and leases"]
        D[("PostgreSQL: jobs, attempts and reservations")]
        C -->|Read and write state| D
    end

    subgraph HOST["Provider's Linux machine — executes work"]
        P["Provider: controls participation"]
        W["Worker agent"]
        E["Container engine: Podman or Docker"]
        J["Restricted job container"]

        P -->|Pause, drain or stop-all| W
        W -->|Start, monitor and clean up| E
        E -->|Standard| S[crun or runc]
        E -->|Sandboxed on verified rootless Podman| G[gVisor runsc]
        S --> J
        G --> J
    end

    R -->|Submit job; check result| C
    W -->|Request work; send heartbeats and results| C
    B["Provider dashboard"] -->|Request a change| C
    C -.->|Return assignment, lease or control request| W
```

**Read this as two areas:** the control plane decides who may run a job and records its state; the provider's machine runs the actual workload. The dashed arrow is a response to a worker request. Workers initiate every controller connection, including lease renewals; the controller needs no inbound access to provider machines.

The provider can [request changes in the dashboard](../providers.md#remote-controls) and reclaim resources locally even when the controller is unavailable. Each provider machine runs its own worker and container engine. In the local lab, the controller, database and worker can all run on the same host.

1. A requester specifies a profile (standard by default) and submits an image, command, CPU/memory request and timeout.
2. A healthy worker asks for work; the controller atomically reserves capacity for the oldest compatible fitting queued job.
3. The worker runs a restricted container while renewing its lease and sending separate heartbeats.
4. After cleanup, the controller records the result and releases the reservation. Lost or preempted attempts requeue only while the attempt budget remains.

## The rules that matter

| Rule | Meaning |
| --- | --- |
| Profile eligibility | The claim and heartbeat must both permit the job's profile. The worker rechecks local permission and isolation before launch. |
| Capacity = contribution minus reservations | CPU utilization is telemetry, not scheduling capacity. |
| Heartbeats every 5 seconds | Health becomes degraded at 15 seconds and offline after 30 seconds without a heartbeat. |
| Leases last 30 seconds; renew every 10 | Heartbeats do not renew ownership. Expired attempts are recovered by a scan approximately every 5 seconds. |
| Execution is at least once | Work may run again after an unrecorded result; workloads should tolerate duplicates. |
| Local provider control wins | `stop-all` reclaims resources without controller connectivity; database release is separate. |
| Reconcile before claiming | Stale owned containers are cleaned; valid surviving work is not adopted; ambiguous ownership requires inspection. |

## Operations quick reference

Run from the repository root with the virtual environment active. See the runbook for prerequisites, worker credentials and image setup.

| Command | Purpose |
| --- | --- |
| `make dev-up COMPOSE=podman-compose` | Start the local database, migrate and run the controller in the foreground |
| `make dev-state` | Inspect jobs, attempts and reservations |
| `mesh-worker` | Heartbeat/reconciliation agent; does not execute jobs |
| `mesh-worker run` | Continuously claim and execute one job at a time |
| `mesh-worker work-once` | Claim and execute at most one job, then exit |
| `mesh-worker pause` / `drain` / `resume` | Change participation; pause/drain leave active work running |
| `mesh-worker stop-all` | Pause and reclaim this worker identity's workloads |
| `mesh-worker reconcile` | Diagnose and reconcile local execution against controller state |
| `make test-execution` | Exercise real end-to-end execution with a running controller |
| `make test-continuous` | Exercise two real workers, controller outage, provider controls and lease recovery |
| `make test-accounts-live` | Revoke an enrolled worker while it executes and verify recovery on another worker |

## Current limits

- [Provider accounts](../providers.md) protect enrolled devices. Anonymous registration applies only to lab mode. Requester APIs remain open on the trusted network.
- Continuous execution handles one attempt at a time per worker process. Use distinct worker identities across hosts.
- Requester cancellation works only for queued jobs. Ordinary failures/timeouts are terminal; only `LOST` and `PREEMPTED` retry.
- `run` preempts work that exceeds revised contribution limits. `work-once` retains its original behavior on contribution changes after admission.
- Workload networking is disabled. Output is limited to 64 KiB tails per stream; providers can inspect workloads and their data.
- `make test-local` covers runtime and assignment checks, not every suite. Recovery/provider/reconciliation tests own their controller; scheduler tests require a destructive reset. Follow the runbook's setup table.
