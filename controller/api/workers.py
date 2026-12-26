from typing import Annotated
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy import select

from common.logging import event
from common.auth.tokens import issue_token
from common.schemas.assignments import ClaimRequest, WorkAssignment
from common.schemas.workers import (
    HeartbeatResponse, RegisteredWorker, WorkerRegistration, WorkerView, WorkerHeartbeat, WorkerStatus,
)
from controller.api.auth import Bearer, DatabaseSession, authenticated_worker, consume_enrollment, unauthorized
from controller.config import get_settings
from controller.services.controls import exchange_control
from controller.services.lease_policy import controller_now
from controller.services.worker_health import worker_status
from controller.models.worker import Worker
from controller.scheduler.claims import claim_job

router = APIRouter(prefix="/v1/workers", tags=["workers"])


def create_worker(registration, response, session, provider_id=None):
    token, token_hash = issue_token()
    worker = Worker(**registration.model_dump(), token_hash=token_hash)
    if provider_id is not None:
        worker.provider_id = provider_id
        worker.enrolled_at = controller_now(session)
    session.add(worker)
    session.commit()
    session.refresh(worker)
    response.headers["Cache-Control"] = "no-store"
    return RegisteredWorker(**WorkerView.model_validate(worker).model_dump(), token=token)


def require_lab():
    if not get_settings().allow_unowned_workers:
        raise HTTPException(403, "Unowned workers disabled. Use provider enrollment and device inventory.")


@router.post("/register", response_model=RegisteredWorker, status_code=status.HTTP_201_CREATED)
def register_worker(registration: WorkerRegistration, response: Response, session: DatabaseSession):
    require_lab()
    return create_worker(registration, response, session)


@router.post("/enroll", response_model=RegisteredWorker, status_code=201)
def enroll_worker(registration: WorkerRegistration, credentials: Bearer,
                  response: Response, session: DatabaseSession):
    if not credentials:
        raise unauthorized("enrollment")
    owner = consume_enrollment(session, credentials.credentials)
    return create_worker(registration, response, session, owner)


@router.post("/{worker_id}/link", response_model=WorkerView)
def link_worker(worker: Annotated[Worker, Depends(authenticated_worker)],
                session: DatabaseSession, response: Response,
                enrollment: Annotated[str | None, Header(alias="X-MeshCompute-Enrollment")] = None):
    if worker.provider_id is not None:
        raise HTTPException(409, "Worker already belongs to a provider")
    if not enrollment:
        raise unauthorized("enrollment")
    owner = consume_enrollment(session, enrollment)
    worker.enrolled_at = controller_now(session)
    worker.provider_id = owner
    session.commit()
    response.headers["Cache-Control"] = "no-store"
    event(logging.getLogger(__name__), "device.linked", worker_id=worker.id)
    return worker


@router.get("", response_model=list[WorkerStatus])
def list_workers(
    session: DatabaseSession,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[WorkerStatus]:
    require_lab()
    workers = session.scalars(
        select(Worker).where(Worker.provider_id.is_(None))
        .order_by(Worker.created_at, Worker.id).limit(limit).offset(offset)
    )
    now = datetime.now(timezone.utc)
    return [worker_status(worker, now) for worker in workers]


@router.post("/{worker_id}/heartbeat", response_model=HeartbeatResponse)
def heartbeat(
    payload: WorkerHeartbeat,
    worker: Annotated[Worker, Depends(authenticated_worker)],
    session: DatabaseSession,
    response: Response,
) -> HeartbeatResponse:
    # Authentication already holds the worker row lock through commit.
    old_state = worker.state
    now = controller_now(session)
    request = exchange_control(worker, payload, now)
    worker.agent_version = payload.agent_version
    worker.last_heartbeat = now
    worker.state = payload.state
    worker.cpu_architecture = payload.cpu_architecture
    for field in (
        "cpu_physical", "cpu_physical_cores", "cpu_contributed",
        "memory_physical_mb", "memory_contributed_mb",
    ):
        setattr(worker, field, getattr(payload.resources, field))
    worker.executors = payload.executors.model_dump()
    worker.container_engines = payload.container_engines.model_dump() if payload.container_engines else None
    worker.execution_profiles = payload.execution_profiles.model_dump(mode="json") if payload.execution_profiles else None
    worker.telemetry = payload.telemetry.model_dump()
    session.flush()
    result = HeartbeatResponse(**worker_status(worker, now).model_dump(), control_request=request)
    session.commit()
    response.headers["Cache-Control"] = "no-store"
    if old_state != payload.state:
        event(logging.getLogger(__name__), "worker.state_changed", worker_id=result.id, state=payload.state)
    return result


@router.post("/{worker_id}/claim", response_model=WorkAssignment, responses={204: {"description": "No work"}})
def claim(
    worker: Annotated[Worker, Depends(authenticated_worker)],
    session: DatabaseSession,
    payload: Annotated[ClaimRequest | None, Body()] = None,
) -> WorkAssignment | Response:
    assignment = claim_job(session, worker.id, **(payload or ClaimRequest()).model_dump())
    if assignment is None:
        return Response(status_code=204)
    return assignment
