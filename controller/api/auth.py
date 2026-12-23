import secrets
from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException, Request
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
SESSION_COOKIE = "meshcompute_provider"
PROVIDER_PATH = "/v1/providers"


def unauthorized(kind: str) -> HTTPException:
    return HTTPException(401, f"Invalid {kind} credentials", headers={"WWW-Authenticate": "Bearer"})


def require_dashboard(request: Request):
    """Only same-origin dashboard fetches may establish or use a cookie session."""
    origin = request.headers.get("origin")
    check_origin = origin is not None or request.method != "GET"
    loopback = request.url.hostname in ("localhost", "127.0.0.1", "::1")
    if (request.headers.get("x-meshcompute-dashboard") != "1"
            or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
            or (check_origin and origin != f"{request.url.scheme}://{request.url.netloc}")
            or (request.url.scheme != "https" and not loopback)):
        raise HTTPException(403, "Use the dashboard on the controller origin over HTTPS or loopback")


def provider_key(request: Request, credentials: Bearer) -> str:
    if credentials:
        token = credentials.credentials
    else:
        token = request.cookies.get(SESSION_COOKIE)
        if not token or "authorization" in request.headers:
            raise unauthorized("provider")
        require_dashboard(request)
    return token_digest(token)


SessionKey = Annotated[str, Depends(provider_key)]


def active_session(session: Session, key: str) -> ProviderSession | None:
    # A completed logout must also fence requests waiting on this session.
    login = session.get(ProviderSession, key, with_for_update=True)
    return login if login and login.expires_at > controller_now(session) else None


def provider_session(request: Request, key: SessionKey, session: DatabaseSession) -> ProviderSession:
    login = active_session(session, key)
    if login is None:
        raise unauthorized("provider")
    # Another tab may have replaced the shared cookie since this view loaded.
    if "authorization" not in request.headers:
        if request.headers.get("x-meshcompute-provider") != str(login.provider_id):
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
