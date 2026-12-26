from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, defer

from common.logging import attempt_context, event
from common.schemas.assignments import WorkAssignment
from common.schemas.jobs import JobResources
from common.schemas.profiles import STANDARD, Profile
from common.schemas.states import AttemptState, JobState
from controller import metrics
from controller.models.job_attempt import JobAttempt
from controller.models.worker import Worker
from controller.models.worker_allocation import WorkerAllocation
from controller.scheduler import eligibility, policy
from controller.services.lease_policy import controller_now, deadline, timing


def claim_job(session: Session, worker_id: UUID, *, single_attempt: bool = False,
              execution_profiles: frozenset[Profile] = STANDARD) -> WorkAssignment | None:
    """Claim the oldest fitting job. The worker lock serializes its reservations."""
    # Authentication may have loaded this identity before waiting for the lock.
    # populate_existing ensures current contribution, participation and capabilities.
    worker = session.scalar(
        select(Worker).where(Worker.id == worker_id)
        .options(defer(Worker.cpu_reserved), defer(Worker.memory_reserved_mb))
        .with_for_update().execution_options(populate_existing=True)
    )
    if worker is None or not eligibility.worker_can_claim(worker, datetime.now(timezone.utc)):
        metrics.no_work.labels("worker_ineligible").inc()
        return None

    if single_attempt and eligibility.has_active_attempt(session, worker_id):
        # A timed-out claim can commit after the worker's reconciliation
        # snapshot. Make the single-attempt check under the same worker lock.
        metrics.no_work.labels("worker_busy").inc()
        return None

    capacity = eligibility.available_capacity(session, worker)
    if not capacity.has_room():
        metrics.no_work.labels("insufficient_capacity").inc()
        return None

    candidates = eligibility.eligible_jobs(worker, capacity, execution_profiles)
    job = session.scalar(
        policy.oldest_first(candidates).limit(1).with_for_update(skip_locked=True)
    )
    if job is None:
        metrics.no_work.labels("no_fitting_job").inc()
        return None
    cpu_reserved = Decimal(str(job.cpu_requested))
    if cpu_reserved > capacity.cpu:
        # Verify the exact ledger amount before writing any reservation.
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
        cpu_reserved=cpu_reserved, memory_reserved_mb=job.memory_requested_mb,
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
