"""Exercise the HTTP API against an isolated, migrated PostgreSQL schema."""
import argparse
import asyncio
from contextlib import ExitStack
import os
import secrets
from tempfile import TemporaryDirectory
from uuid import uuid4

from alembic import command
from alembic.config import Config
import httpx
from sqlalchemy import create_engine, make_url, text

from common.auth.tokens import issue_token, token_digest
from controller.config import get_settings
from controller.database import get_engine
from controller.main import app
from controller.services.recovery import recover_expired

REGISTRATION = dict(name="laptop", agent_version="0.1.0")
HEARTBEAT = dict(
    agent_version="0.1.0", state="HEALTHY", cpu_architecture="x86_64",
    resources=dict(cpu_physical=2, cpu_contributed=1, cpu_allocatable=1,
                   memory_physical_mb=1024, memory_contributed_mb=256, memory_allocatable_mb=256),
    telemetry=dict(cpu_usage_percent=0, memory_available_mb=512),
    executors=dict(container=True), container_engines=dict(podman=True, docker=False),
)


async def exercise(api, legacy, original):
    async def call(method, path, expected, token=None, payload=None, **headers):
        if token:
            headers["Authorization"] = "Bearer " + token
        r = await api.request(method, "/v1/" + path, headers=headers, json=payload)
        assert r.status_code == expected, (method, path, r.status_code, expected)
        if expected in (200, 201) and (path.startswith("providers/") or path == "workers/enroll"):
            assert r.headers.get("cache-control") == "no-store"
        return r.json() if r.content else None

    async def account(name):
        body = dict(username=name, password=secrets.token_urlsafe(24))
        view = await call("POST", "providers/register", 201, payload=body)
        assert set(view) == {"id", "username", "created_at"} and view["username"] == name.lower()
        await call("POST", "providers/register", 409, payload=dict(body, username=name.lower()))
        await call("POST", "providers/login", 401, payload=dict(body, password=secrets.token_urlsafe(24)))
        login = await call("POST", "providers/login", 200, payload=body)
        assert await call("GET", "providers/me", 200, login["token"]) == view
        with get_engine().connect() as db:
            stored = db.scalar(text("SELECT password_hash FROM providers WHERE id=:id"), {"id": view["id"]})
            assert stored.startswith("scrypt$") and body["password"] not in stored
            assert db.scalar(text("SELECT count(*) FROM provider_sessions WHERE token_hash=:h"),
                             {"h": token_digest(login["token"])}) == 1
        return login["token"]

    async def grant(owner):
        return await call("POST", "providers/enrollments", 201, owner)

    bad = await call("POST", "providers/register", 422, payload=dict(username="abc", password="redaction-test"))
    assert "redaction-test" not in str(bad)
    a, b = await account("Alice"), await account("Bob")
    await call("GET", "providers/devices", 401)
    await call("GET", "workers", 403)
    await call("POST", "workers/register", 403, payload=REGISTRATION)
    await call("POST", "workers/enroll", 401, a, REGISTRATION)
    await call("POST", "providers/enrollments", 401, original)
    print("PASS account access, uniqueness, password redaction and separate bearer scopes")

    ticket = await grant(a)
    pending = await call("GET", "providers/enrollments", 200, a)
    assert pending == [dict(id=ticket["id"], expires_at=ticket["expires_at"])]
    assert await call("GET", "providers/enrollments", 200, b) == []
    cancel = "providers/enrollments/" + ticket["id"]
    await call("DELETE", cancel, 404, b)
    await call("DELETE", cancel, 204, a)
    await call("POST", "workers/enroll", 401, ticket["token"], REGISTRATION)
    expired = await grant(a)
    with get_engine().begin() as db:
        db.execute(text("UPDATE device_enrollments SET expires_at=clock_timestamp() WHERE id=:id"),
                   {"id": expired["id"]})
    await call("POST", "workers/enroll", 401, expired["token"], REGISTRATION)

    ticket = await grant(a)
    await call("GET", "providers/me", 401, ticket["token"])
    await call("POST", "workers/enroll", 422, ticket["token"], dict(REGISTRATION, provider_id=str(uuid4())))
    headers = {"Authorization": "Bearer " + ticket["token"]}
    responses = await asyncio.gather(*(api.post("/v1/workers/enroll", json=REGISTRATION, headers=headers)
                                       for _ in range(4)))
    assert sorted(r.status_code for r in responses) == [201, 401, 401, 401]
    worker = next(r.json() for r in responses if r.status_code == 201)
    credential = worker["token"]
    assert credential != ticket["token"]
    await call("POST", "workers/enroll", 401, ticket["token"], REGISTRATION)
    print("PASS cancelled, expired and concurrently redeemed one-time grants")

    device = "providers/devices/" + worker["id"]
    path = "workers/" + worker["id"]
    assert await call("GET", "providers/devices", 200, b) == []
    await call("GET", device, 404, b)
    await call("POST", device + "/revoke", 404, b)
    await call("POST", device + "/revoke", 401, credential)
    await call("POST", path + "/heartbeat", 401, a, HEARTBEAT)
    await call("POST", path + "/heartbeat", 200, credential, HEARTBEAT)
    inventory = await call("GET", "providers/devices", 200, a)
    assert len(inventory) == 1 and inventory[0]["state"] == "HEALTHY" and "token" not in str(inventory)
    assert inventory[0]["container_engines"]["podman"]
    grant_b = await grant(b)
    proof = {"X-MeshCompute-Enrollment": grant_b["token"]}
    await call("POST", path + "/link", 409, credential, **proof)
    old = f"workers/{legacy}"
    await call("POST", old + "/link", 401, credential, **proof)
    await call("POST", old + "/link", 200, original, **proof)
    await call("POST", old + "/heartbeat", 200, original, HEARTBEAT)
    assert (await call("GET", "providers/devices", 200, b))[0]["id"] == str(legacy)
    get_settings().allow_unowned_workers = True
    assert await call("GET", "workers", 200) == []
    get_settings().allow_unowned_workers = False
    print("PASS migration, proof of existing worker access, ownership isolation and private inventory")

    job = await call("POST", "jobs", 201, payload=dict(
        name="lease", runtime="container", image="localhost/sample:dev", command=["true"],
        resources=dict(cpu=0.5, memory_mb=128), timeout_seconds=60, max_attempts=2))
    assignment = await call("POST", path + "/claim", 200, credential)
    attempt = path + "/attempts/" + assignment["attempt_id"]
    start = dict(container_engine="podman")
    await call("POST", attempt + "/start", 200, credential, start)
    await call("POST", attempt + "/renew", 200, credential)
    revoked = await call("POST", device + "/revoke", 200, a)
    assert revoked["state"] == "REVOKED" and revoked["resources"]["cpu_reserved"] == .5
    assert revoked["resources"]["cpu_allocatable"] == 0
    assert (await call("POST", device + "/revoke", 200, a))["revoked_at"] == revoked["revoked_at"]
    assert 'meshcompute_workers{state="REVOKED"} 1.0' in (await api.get("/metrics")).text
    for route, body in [
        (path + "/heartbeat", HEARTBEAT), (path + "/claim", None), (path + "/reconcile", {}),
        (path + "/link", None), (attempt + "/start", start), (attempt + "/renew", None),
        (attempt + "/missing", {}), (attempt + "/result", dict(start, state="SUCCEEDED", exit_code=0)),
    ]:
        await call("POST", route, 401, credential, body)
    with get_engine().begin() as db:
        assert db.scalar(text("SELECT token_hash FROM workers WHERE id=:id"), {"id": worker["id"]}) is None
        assert db.scalar(text("SELECT count(*) FROM worker_allocations")) == 1
        db.execute(text("UPDATE job_attempts SET lease_expires_at=clock_timestamp() WHERE id=:id"),
                   {"id": assignment["attempt_id"]})
    assert recover_expired() == 1 and recover_expired() == 0
    assert (await call("GET", device, 200, a))["resources"]["cpu_reserved"] == 0
    retry = await call("POST", old + "/claim", 200, original)
    assert retry["job_id"] == job["id"] and retry["attempt_id"] != assignment["attempt_id"]
    retry_path = old + "/attempts/" + retry["attempt_id"]
    await call("POST", retry_path + "/start", 200, original, start)
    await call("POST", retry_path + "/result", 200, original, dict(start, state="SUCCEEDED", exit_code=0))
    print("PASS revocation blocks all worker calls, preserves the active lease and permits recovery elsewhere")

    await call("POST", "providers/logout", 204, a)
    await call("GET", "providers/me", 401, a)
    with get_engine().begin() as db:
        db.execute(text("UPDATE provider_sessions SET expires_at=clock_timestamp()"))
    await call("GET", "providers/me", 401, b)
    print("PASS provider session logout and expiry")


def live_revocation():
    from local_test.lab import Lab, LabError
    from local_test.provider import control, running, worker
    from local_test.real_worker import acquire, lock_file
    from local_test.recovery import RecoveryLab, until

    with ExitStack() as stack:
        for name in ("real-worker-test.lock", "real-worker.lock"):
            if not acquire(stack.enter_context(lock_file(name))):
                raise LabError("Stop lab helper agents before testing revocation")
        os.environ["MESHCOMPUTE_WORKER_STATE_DIR"] = stack.enter_context(TemporaryDirectory())
        lab = Lab()
        stack.callback(lab.close)
        h = RecoveryLab(lab, os.environ.get("MESHCOMPUTE_WORKER_CONTAINER_ENGINE", "auto"))
        stack.callback(h.close)
        h.start_controller()
        account = dict(username="live-test", password=secrets.token_urlsafe(24))
        lab.request("POST", "/v1/providers/register", json=account)
        owner = lab.auth(lab.request("POST", "/v1/providers/login", json=account).json())

        def enroll(name):
            token = lab.request("POST", "/v1/providers/enrollments", headers=owner).json()
            return lab.request("POST", "/v1/workers/enroll", headers=lab.auth(token),
                               json=dict(REGISTRATION, name=name)).json()

        first, second = enroll("first"), enroll("second")
        process = h.spawn(first, action="run")
        until(lambda: worker(h, first)["state"] == "HEALTHY", "Missing enrolled heartbeat")
        job = h.submit("revoke-running", seconds=15)
        active = running(h, job)
        h.orphans.add(active["id"])
        lab.request("POST", f"/v1/providers/devices/{first['id']}/revoke", headers=owner)
        assert process.wait(timeout=22) != 0
        assert h.api.get(f"/containers/meshcompute-{active['id']}/json").status_code == 404
        assert h.reserved(active) and worker(h, first)["state"] == "REVOKED"
        control(h, first, "stop-all")
        assert control(h, first, "status")["participation"] == "PAUSED"
        until(lambda: h.attempt(job)["state"] == "LOST", "Lease never recovered", 45)
        h.lost(job)
        assert h.finish(second, job, 2)["worker_id"] == second["id"]
        print(f"PASS live {h.actual} revocation, cleanup, local stop-all, lease expiry and retry elsewhere")


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Also run two real Linux workers")
    args = parser.parse_args()
    settings = get_settings()
    url = make_url(settings.database_url)
    if url.host not in ("localhost", "127.0.0.1", "::1") or not (url.database or "").startswith("meshcompute"):
        raise SystemExit("Use a loopback meshcompute* lab database.")
    schema = "accounts_test_" + uuid4().hex
    admin = create_engine(url)
    with admin.begin() as db:
        db.execute(text(f"CREATE SCHEMA {schema}"))
    try:
        os.environ["PGOPTIONS"] = f"-csearch_path={schema}"
        settings.allow_unowned_workers = False
        with get_engine().connect() as db:
            if db.scalar(text("SELECT current_schema()")) != schema:
                raise SystemExit("Could not isolate the test schema")
        config = Config("alembic.ini")
        command.upgrade(config, "0006")
        legacy = uuid4()
        original, digest = issue_token()
        with get_engine().begin() as db:
            db.execute(text("""INSERT INTO workers(id,name,token_hash,agent_version,state)
                               VALUES(:id,'existing',:digest,'0.1.0','REGISTERING')"""),
                       {"id": legacy, "digest": digest})
        command.upgrade(config, "head")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            await exercise(api, legacy, original)
        if args.live:
            await asyncio.to_thread(live_revocation)
    finally:
        get_engine().dispose()
        with admin.begin() as db:
            db.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


if __name__ == "__main__":
    asyncio.run(main())
