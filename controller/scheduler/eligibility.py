"""Hard constraints for one worker pull. Read worker state under its row lock."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from math import inf, nextafter
from uuid import UUID

from sqlalchemy import ColumnElement, Select, and_, func, select
from sqlalchemy.orm import Session

from common.schemas.profiles import STANDARD, Profile
from common.schemas.states import JobState, WorkerState
from controller.models.job import Job
from controller.models.job_attempt import JobAttempt
from controller.models.worker import Worker
from controller.models.worker_allocation import WorkerAllocation
from controller.services.controls import control_busy
from controller.services.lease_policy import ACTIVE_ATTEMPTS
from controller.services.worker_health import effective_worker_state


def worker_can_claim(worker: Worker, now: datetime) -> bool:
    state = effective_worker_state(worker.last_heartbeat, worker.state, worker.executors, now)
    return state == WorkerState.HEALTHY and not control_busy(worker, now)


def has_active_attempt(session: Session, worker_id: UUID) -> bool:
    return session.scalar(select(JobAttempt.id).where(
        JobAttempt.worker_id == worker_id, JobAttempt.state.in_(ACTIVE_ATTEMPTS),
    ).limit(1)) is not None


@dataclass(frozen=True)
class Capacity:
    cpu: Decimal
    memory_mb: int

    def has_room(self) -> bool:
        return self.cpu > 0 and self.memory_mb > 0


def available_capacity(session: Session, worker: Worker) -> Capacity:
    # Use a fresh statement after acquiring the lock. A claim that committed
    # during the lock wait may have changed the ledger without updating Worker.
    reserved_cpu, reserved_memory = session.execute(select(
        func.coalesce(func.sum(WorkerAllocation.cpu_reserved), 0),
        func.coalesce(func.sum(WorkerAllocation.memory_reserved_mb), 0),
    ).where(WorkerAllocation.worker_id == worker.id)).one()
    return Capacity(
        Decimal(str(worker.cpu_contributed)) - reserved_cpu,
        worker.memory_contributed_mb - reserved_memory,
    )


def resources_fit(capacity: Capacity) -> ColumnElement[bool]:
    # Job requests are floats, reservations are Decimal(str(request)). If the
    # bound rounds up, an oversized row could hide a fitting one behind LIMIT 1.
    cpu_limit = float(capacity.cpu)
    if Decimal(str(cpu_limit)) > capacity.cpu:
        cpu_limit = nextafter(cpu_limit, -inf)
    return and_(
        Job.cpu_requested <= cpu_limit,
        Job.memory_requested_mb <= capacity.memory_mb,
    )


def runtime_compatible(worker: Worker) -> ColumnElement[bool]:
    return Job.runtime.in_([name for name, usable in worker.executors.items() if usable])


def compatible_profiles(worker: Worker, claim_profiles: frozenset[Profile]) -> frozenset[Profile]:
    # Heartbeat and claim must independently opt in. A legacy process may
    # reuse an identity that just advertised support for a newer profile.
    report = worker.execution_profiles
    if report is None:
        return claim_profiles & STANDARD
    return claim_profiles.intersection(report["supported"], report["effective"])


def provider_authorized_profiles(worker: Worker) -> frozenset[Profile]:
    # The worker applies its local ceiling and any narrower remote selection.
    report = worker.execution_profiles
    return frozenset(report["permitted"]) if report is not None else STANDARD


def eligible_jobs(worker: Worker, capacity: Capacity, claim_profiles: frozenset[Profile]) -> Select[tuple[Job]]:
    """Build the unordered candidate set. PostgreSQL evaluates every job predicate."""
    profiles = compatible_profiles(worker, claim_profiles) & provider_authorized_profiles(worker)
    return select(Job).where(
        Job.state == JobState.QUEUED,
        resources_fit(capacity),
        runtime_compatible(worker),
        Job.execution_profile.in_(profiles),
    )
