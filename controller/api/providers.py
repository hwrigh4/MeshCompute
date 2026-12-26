"""Provider sessions and private device inventory. Workers never need a login."""
from datetime import timedelta
import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from common.auth.tokens import issue_token, token_digest
from common.logging import event
from common.schemas.controls import ControlRecord, ControlRequest
from common.schemas.providers import (
    DeviceView, EnrollmentGrant, Login, PasswordChange, PendingEnrollment, ProviderCredentials, ProviderView,
)
from common.schemas.states import WorkerState
from controller.api.auth import (
    PROVIDER_PATH, SESSION_COOKIE, DatabaseSession, SessionKey, active_session,
    provider_session, require_dashboard, unauthorized,
)
from controller.api.jobs import JobRoute
from controller.models.provider import DeviceEnrollment, Provider, ProviderSession
from controller.models.worker import Worker
from controller.services.controls import last_control, queue_control
from controller.services.lease_policy import controller_now
from controller.services.passwords import hash_password, verify_password
from controller.services.worker_health import worker_status

SESSION_TTL = timedelta(hours=12)
ENROLLMENT_TTL = timedelta(minutes=10)
LoginSession = Annotated[ProviderSession, Depends(provider_session)]
logger = logging.getLogger(__name__)


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


# The shared validation route omits rejected request values from 422 responses.
router = APIRouter(prefix=PROVIDER_PATH, tags=["providers"], route_class=JobRoute,
                   dependencies=[Depends(no_store)])


@router.post("/register", status_code=201, response_model=ProviderView)
def register(payload: ProviderCredentials, session: DatabaseSession):
    provider = session.scalar(insert(Provider).values(
        username=payload.username, password_hash=hash_password(payload.password),
    ).on_conflict_do_nothing(index_elements=[Provider.username]).returning(Provider))
    if provider is None:
        raise HTTPException(409, "Username unavailable")
    result = ProviderView.model_validate(provider)
    session.commit()
    event(logger, "provider.registered")
    return result


@router.post("/login", response_model=Login)
def login(payload: ProviderCredentials, session: DatabaseSession):
    # Serialize session issuance with password rotation. A login that checked
    # the old password must not create a session after rotation commits.
    provider = session.scalar(select(Provider).where(Provider.username == payload.username)
                              .with_for_update(read=True))
    if not verify_password(payload.password, provider.password_hash if provider else None):
        raise unauthorized("provider")
    now = controller_now(session)
    token, digest = issue_token()
    session.execute(delete(ProviderSession).where(
        ProviderSession.provider_id == provider.id, ProviderSession.expires_at <= now,
    ))
    session.add(ProviderSession(provider_id=provider.id, token_hash=digest, expires_at=now + SESSION_TTL))
    session.commit()
    return Login(token=token, expires_at=now + SESSION_TTL)


@router.post("/browser-session", status_code=204, dependencies=[Depends(require_dashboard)])
def browser_session(payload: ProviderCredentials, session: DatabaseSession, request: Request, response: Response):
    issued = login(payload, session)
    response.set_cookie(
        SESSION_COOKIE, issued.token, max_age=int(SESSION_TTL.total_seconds()), path=PROVIDER_PATH,
        httponly=True, secure=request.url.scheme == "https", samesite="strict",
    )


@router.get("/me", response_model=ProviderView)
def me(login: LoginSession, session: DatabaseSession):
    return session.get(Provider, login.provider_id)


@router.get("/browser-session", response_model=ProviderView | None, dependencies=[Depends(require_dashboard)])
def current_browser_session(request: Request, session: DatabaseSession):
    token = request.cookies.get(SESSION_COOKIE)
    login = active_session(session, token_digest(token)) if token else None
    return me(login, session) if login else None


def clear_browser_cookie(request: Request, response: Response):
    if "authorization" not in request.headers:
        response.delete_cookie(SESSION_COOKIE, path=PROVIDER_PATH, httponly=True,
                               secure=request.url.scheme == "https", samesite="strict")


@router.post("/logout", status_code=204)
def logout(login: LoginSession, session: DatabaseSession, request: Request, response: Response):
    session.delete(login)
    session.commit()
    clear_browser_cookie(request, response)


@router.post("/password", status_code=204)
def change_password(payload: PasswordChange, key: SessionKey, session: DatabaseSession,
                    request: Request, response: Response):
    # Lock the account before any session rows, including when two sessions
    # rotate together. FOR NO KEY UPDATE permits concurrent FK checks on grants.
    provider = session.scalar(select(Provider).join(ProviderSession)
                              .where(ProviderSession.token_hash == key)
                              .with_for_update(of=Provider, key_share=True))
    if provider is None:
        raise unauthorized("provider")
    provider_session(request, key, session)
    if not verify_password(payload.current_password, provider.password_hash):
        raise HTTPException(403, "Incorrect current password")
    if payload.current_password == payload.new_password:
        raise HTTPException(422, "Choose a different password")
    provider.password_hash = hash_password(payload.new_password)
    session.execute(delete(ProviderSession).where(ProviderSession.provider_id == provider.id))
    session.commit()
    clear_browser_cookie(request, response)
    event(logger, "provider.password_changed")


@router.post("/enrollments", status_code=201, response_model=EnrollmentGrant)
def issue_enrollment(login: LoginSession, session: DatabaseSession):
    now = controller_now(session)
    session.execute(delete(DeviceEnrollment).where(
        DeviceEnrollment.provider_id == login.provider_id, DeviceEnrollment.expires_at <= now,
    ))
    token, digest = issue_token()
    grant = DeviceEnrollment(provider_id=login.provider_id, token_hash=digest, expires_at=now + ENROLLMENT_TTL)
    session.add(grant)
    session.flush()
    result = EnrollmentGrant(id=grant.id, token=token, expires_at=grant.expires_at)
    session.commit()
    return result


@router.get("/enrollments", response_model=list[PendingEnrollment])
def pending_enrollments(login: LoginSession, session: DatabaseSession,
                        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
                        offset: Annotated[int, Query(ge=0)] = 0):
    return list(session.scalars(select(DeviceEnrollment).where(
        DeviceEnrollment.provider_id == login.provider_id,
        DeviceEnrollment.expires_at > controller_now(session),
    ).order_by(DeviceEnrollment.expires_at, DeviceEnrollment.id).limit(limit).offset(offset)))


@router.delete("/enrollments/{enrollment_id}", status_code=204)
def cancel_enrollment(enrollment_id: UUID, login: LoginSession, session: DatabaseSession):
    removed = session.scalar(delete(DeviceEnrollment).where(
        DeviceEnrollment.id == enrollment_id, DeviceEnrollment.provider_id == login.provider_id,
    ).returning(DeviceEnrollment.id))
    if removed is None:
        raise HTTPException(404, "Enrollment not found")
    session.commit()


def device_view(worker, now):
    return DeviceView(**worker_status(worker, now).model_dump(),
                      control=worker.control, last_control=last_control(worker, now),
                      enrolled_at=worker.enrolled_at, revoked_at=worker.revoked_at)


@router.get("/devices", response_model=list[DeviceView])
def devices(login: LoginSession, session: DatabaseSession,
            limit: Annotated[int, Query(ge=1, le=1000)] = 100,
            offset: Annotated[int, Query(ge=0)] = 0):
    now = controller_now(session)
    workers = session.scalars(select(Worker).where(Worker.provider_id == login.provider_id)
                              .order_by(Worker.enrolled_at, Worker.id).limit(limit).offset(offset))
    return [device_view(worker, now) for worker in workers]


def owned_worker(session, login, worker_id, *, lock=False):
    query = select(Worker).where(Worker.id == worker_id, Worker.provider_id == login.provider_id)
    worker = session.scalar(query.with_for_update() if lock else query)
    if worker is None:
        raise HTTPException(404, "Device not found")
    return worker


@router.get("/devices/{worker_id}", response_model=DeviceView)
def device(worker_id: UUID, login: LoginSession, session: DatabaseSession):
    return device_view(owned_worker(session, login, worker_id), controller_now(session))


@router.post("/devices/{worker_id}/controls", status_code=202, response_model=ControlRecord)
def control(worker_id: UUID, payload: ControlRequest, login: LoginSession, session: DatabaseSession):
    worker = owned_worker(session, login, worker_id, lock=True)
    record = queue_control(worker, payload, controller_now(session))
    if record is None:
        raise HTTPException(409, "Refresh the device and check availability, pending requests and local limits")
    session.commit()
    event(logger, "device.control_requested", worker_id=worker_id, action=record.action)
    return record


@router.post("/devices/{worker_id}/revoke", response_model=DeviceView)
def revoke(worker_id: UUID, login: LoginSession, session: DatabaseSession):
    worker = owned_worker(session, login, worker_id, lock=True)
    now = controller_now(session)
    if worker.revoked_at is None:
        # A disconnected process may still be executing. Leave every lease
        # and reservation in place for the existing expiry/recovery transaction.
        worker.revoked_at = now
        worker.state = WorkerState.REVOKED
        worker.token_hash = None
        worker.control = None
        record = last_control(worker, now)
        if record and record.status in ("PENDING", "SENT"):
            record.status = "REJECTED" if record.status == "PENDING" else "UNCONFIRMED"
            worker.last_control = record.model_dump(mode="json")
        worker.cpu_contributed = worker.memory_contributed_mb = 0
        session.commit()
        event(logger, "device.revoked", worker_id=worker_id)
    return device_view(worker, now)
