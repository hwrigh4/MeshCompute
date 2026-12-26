from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from controller import metrics
from common.logging import event, attempt_context
from common.schemas.assignments import WorkAssignment
from common.schemas.profiles import STANDARD, Profile
from common.schemas.jobs import JobResources
from common.schemas.states import AttemptState, JobState, WorkerState
from controller.models.job import Job
from controller.models.job_attempt import JobAttempt
from controller.models.worker import Worker
from controller.models.worker_allocation import WorkerAllocation
from controller.services.controls import control_busy
from controller.services.lease_policy import ACTIVE_ATTEMPTS, controller_now, deadline, timing
from controller.services.worker_health import effective_worker_state


def claim_job(session: Session, worker_id: UUID, *, single_attempt: bool = False,
              execution_profiles: frozenset[Profile] = STANDARD) -> WorkAssignment | None:
    """Claim the oldest fitting job. The worker lock serializes its reservations."""
    worker = session.scalar(
        select(Worker).where(Worker.id == worker_id).with_for_update()
        .execution_options(populate_existing=True)
    )
    # Authentication may have loaded this identity before waiting for the lock.
    # populate_existing ensures current contribution, participation and capabilities.
    now = datetime.now(timezone.utc)
    if worker is None or control_busy(worker, now) or effective_worker_state(
        worker.last_heartbeat, worker.state, worker.executors, now,
    ) != WorkerState.HEALTHY:
        metrics.no_work.labels("worker_ineligible").inc()
        return None

    if single_attempt and session.scalar(select(JobAttempt.id).where(
        JobAttempt.worker_id == worker_id, JobAttempt.state.in_(ACTIVE_ATTEMPTS),
    ).limit(1)) is not None:
        # A timed-out claim can commit after the worker's reconciliation
        # snapshot. Make the single-attempt check under the same worker lock.
        metrics.no_work.labels("worker_busy").inc()
        return None

    allocations = session.scalars(select(WorkerAllocation).where(WorkerAllocation.worker_id == worker_id))
    reserved_cpu = Decimal(0)
    reserved_memory = 0
    for allocation in allocations:
        # Decimal arithmetic avoids 0.3 - 0.1 rounding below a 0.2 CPU request.
        reserved_cpu += allocation.cpu_reserved
        reserved_memory += allocation.memory_reserved_mb
    available_cpu = Decimal(str(worker.cpu_contributed)) - reserved_cpu
    available_memory = worker.memory_contributed_mb - reserved_memory
    if available_cpu <= 0 or available_memory <= 0:
        metrics.no_work.labels("insufficient_capacity").inc()
        return None

    # Both messages must opt in. An older process can reuse a freshly
    # heartbeating identity without understanding an assignment's new fields.
    report = worker.execution_profiles
    profiles = execution_profiles.intersection(report["effective"] if report is not None else STANDARD)
    runtimes = [runtime for runtime, usable in worker.executors.items() if usable]
    job = session.scalar(
        select(Job).where(
            Job.state == JobState.QUEUED,
            Job.runtime.in_(runtimes),
            Job.execution_profile.in_(profiles),
            Job.cpu_requested <= float(available_cpu),
            Job.memory_requested_mb <= available_memory,
        ).order_by(Job.created_at, Job.id).limit(1).with_for_update(skip_locked=True)
    )
    if job is None:
        metrics.no_work.labels("no_fitting_job").inc()
        return None
    if Decimal(str(job.cpu_requested)) > available_cpu:
        # Guard the boundary where conversion to float for SQL rounded upward.
        metrics.no_work.labels("insufficient_capacity").inc()
        return None
    attempt_number = session.scalar(
        select(func.coalesce(func.max(JobAttempt.attempt_number), 0))
        .where(JobAttempt.job_id == job.id)
    ) + 1
    if attempt_number > job.max_attempts:
        # Repair inconsistent queued state without creating excess attempts.
        job.state = JobState.FAILED
        job.completed_at = controller_now(session)
        session.commit()
        metrics.job_terminal(job)
        metrics.no_work.labels("attempt_limit").inc()
        return None
    expires_at = deadline(controller_now(session))
    attempt = JobAttempt(
        job_id=job.id, worker_id=worker.id, attempt_number=attempt_number,
        requested_profile=job.execution_profile, state=AttemptState.LEASED, lease_expires_at=expires_at,
    )
    session.add(attempt)
    session.flush()
    session.add(WorkerAllocation(
        job_attempt_id=attempt.id, worker_id=worker.id,
        cpu_reserved=Decimal(str(job.cpu_requested)), memory_reserved_mb=job.memory_requested_mb,
    ))
    job.state = JobState.RUNNING
    # Job RUNNING means assigned; the attempt begins with a real ownership lease.
    assignment = WorkAssignment(
        attempt_id=attempt.id, job_id=job.id, runtime=job.runtime, execution_profile=job.execution_profile,
        image=job.image, command=job.command,
        resources=JobResources(cpu=job.cpu_requested, memory_mb=job.memory_requested_mb),
        timeout_seconds=job.timeout_seconds, **timing(expires_at),
    )
    context = attempt_context(attempt)
    queue_seconds = max(0, (attempt.created_at - job.created_at).total_seconds())
    session.commit()
    metrics.assignments.inc()
    if attempt_number == 1:
        metrics.queue_time.observe(queue_seconds)
    event(metrics.logger, "attempt.assigned", **context)
    return assignment
