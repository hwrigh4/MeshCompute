import secrets
from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from common.auth.tokens import token_digest
from controller.database import get_session
from controller.models.provider import DeviceEnrollment, ProviderSession
from controller.models.worker import Worker
from controller.services.lease_policy import controller_now

bearer = HTTPBearer(auto_error=False)
Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
DatabaseSession = Annotated[Session, Depends(get_session)]


def unauthorized(kind: str) -> HTTPException:
    return HTTPException(401, f"Invalid {kind} credentials", headers={"WWW-Authenticate": "Bearer"})


def provider_session(credentials: Bearer, session: DatabaseSession) -> ProviderSession:
    if not credentials:
        raise unauthorized("provider")
    # A completed logout must also fence requests waiting on this session.
    login = session.get(ProviderSession, token_digest(credentials.credentials), with_for_update=True)
    if login is None or login.expires_at <= controller_now(session):
        raise unauthorized("provider")
    return login


def consume_enrollment(session: Session, token: str) -> UUID:
    grant = session.scalar(select(DeviceEnrollment).where(
        DeviceEnrollment.token_hash == token_digest(token),
    ).with_for_update())
    if grant is None or grant.expires_at <= controller_now(session):
        raise unauthorized("enrollment")
    # The caller commits this deletion together with the ownership change.
    session.delete(grant)
    return grant.provider_id


def authenticated_worker(
    worker_id: UUID,
    credentials: Bearer,
    session: DatabaseSession,
) -> Worker:
    if not credentials:
        raise unauthorized("worker")
    # Check the current credential *under* the worker lock. A waiting claim,
    # renewal or result must see a revocation that committed ahead of it.
    worker = session.get(Worker, worker_id, with_for_update=True, populate_existing=True)
    if (worker is None or worker.revoked_at is not None or not worker.token_hash
            or not secrets.compare_digest(token_digest(credentials.credentials), worker.token_hash)):
        raise unauthorized("worker")
    return worker
