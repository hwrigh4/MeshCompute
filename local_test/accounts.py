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

from local_test.profiles import exercise_profiles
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
        if expected in (200, 201, 202) and (path.startswith("providers/") or path == "workers/enroll"):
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

    await exercise_profiles(api, call, HEARTBEAT, device, a, (path, credential), (old, original))
    job = await call("POST", "jobs", 201, payload=dict(
        name="lease", runtime="container", image="localhost/sample:dev", command=["true"],
        resources=dict(cpu=0.5, memory_mb=128), timeout_seconds=60, max_attempts=2))
    await controls(api, call, device, path, a, b, credential)
    assignment = await call("POST", path + "/claim", 200, credential)
    attempt = path + "/attempts/" + assignment["attempt_id"]
    start = dict(container_engine="podman")
    await call("POST", attempt + "/start", 200, credential, start)
    await call("POST", attempt + "/renew", 200, credential)
    snapshot = (await call("GET", device, 200, a))["control"]
    stop = dict(version=snapshot["version"], action="stop-all")
    await call("POST", device + "/controls", 202, a, stop)
    revoked = await call("POST", device + "/revoke", 200, a)
    assert revoked["control"] is None and revoked["last_control"]["status"] == "REJECTED"
    await call("POST", device + "/controls", 409, a, stop)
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


async def controls(api, call, device, path, owner, other, credential):
    route = device + "/controls"
    snapshot = dict(version=str(uuid4()), local_hold=False, cpu_limit=1, memory_limit_mb=256)
    pause = dict(action="pause", version=snapshot["version"])

    async def heartbeat(**fields):
        return await call("POST", path + "/heartbeat", 200, credential,
                          dict(HEARTBEAT, control=snapshot) | fields)

    async def current():
        return (await call("GET", device, 200, owner))["last_control"]

    await call("POST", route, 409, owner, pause)  # Legacy heartbeat.
    await heartbeat()
    await call("POST", route, 404, other, pause)
    await call("POST", route, 401, credential, pause)
    for body in (dict(action="shell"), dict(cpu=1), dict(action="resources", cpu=1),
                 dict(action="resources", cpu=-1, memory_mb=256), dict(extra="unexpected")):
        await call("POST", route, 422, owner, pause | body)
    await call("POST", route, 409, owner, dict(pause, version=str(uuid4())))
    await call("POST", route, 409, owner, dict(pause, action="resources", cpu=2, memory_mb=256))
    responses = await asyncio.gather(*(api.post("/v1/" + route, json=pause,
        headers={"Authorization": "Bearer " + owner}) for _ in range(2)))
    assert sorted(r.status_code for r in responses) == [202, 409]
    assert (await current())["status"] == "PENDING"
    await call("POST", path + "/claim", 204, credential)
    snapshot.update(version=str(uuid4()), local_hold=True)
    assert not (await heartbeat(state="PAUSED"))["control_request"]
    assert (await current())["status"] == "REJECTED"
    await call("POST", route, 409, owner, dict(action="resume", version=snapshot["version"]))
    snapshot.update(version=str(uuid4()), local_hold=False)
    await heartbeat()
    body = dict(action="resources", cpu=.5, memory_mb=128, version=snapshot["version"])
    request = await call("POST", route, 202, owner, body)
    delivered = (await heartbeat())["control_request"]
    assert delivered["id"] == request["id"] and delivered["status"] == "SENT"
    assert not (await heartbeat(control_result=dict(id=str(uuid4()), status="APPLIED")))["control_request"]
    assert (await current())["status"] == "SENT"
    await call("POST", path + "/claim", 204, credential)
    with get_engine().begin() as db:
        db.execute(text("""UPDATE workers SET
            last_control=jsonb_set(last_control, '{expires_at}', to_jsonb(clock_timestamp()-interval '1 second'))
            WHERE id=:id"""), {"id": device.split("/")[-1]})
    assert (await current())["status"] == "UNCONFIRMED"
    await heartbeat(control_result=dict(id=request["id"], status="FAILED"))
    assert (await current())["status"] == "FAILED"
    await call("POST", route, 202, owner, body)
    with get_engine().begin() as db:
        db.execute(text("""UPDATE workers SET last_heartbeat=clock_timestamp()-interval '1 minute',
            last_control=jsonb_set(last_control, '{expires_at}', to_jsonb(clock_timestamp()-interval '1 second'))
            WHERE id=:id"""), {"id": device.split("/")[-1]})
    assert (await current())["status"] == "EXPIRED"
    await call("POST", route, 409, owner, body)
    assert not (await heartbeat())["control_request"]
    print("PASS owner controls, local override, expiry, single delivery, acknowledgement and concurrency")


async def dashboard(api):
    home = await api.get("/")
    assert home.status_code == 200 and home.content == (await api.get("/dashboard")).content
    assert "frame-ancestors 'none'" in home.headers["content-security-policy"]
    for asset in ("console.js", "controls.js", "fleet.js", "chart.js", "console.css", "mark.svg", "network.svg"):
        assert (await api.get("/dashboard/assets/" + asset)).status_code == 200

    base = "/v1/providers"
    origin = str(api.base_url).rstrip("/")
    account = dict(username="web-test", password=secrets.token_urlsafe(24))
    provider = (await api.post(base + "/register", json=account)).json()
    login = base + "/browser-session"
    assert (await api.post(login, json=account)).status_code == 403
    headers = {"X-MeshCompute-Dashboard": "1", "Origin": origin}
    assert (await api.get(login, headers=headers)).json() is None
    response = await api.post(login, json=account, headers=headers)
    assert response.status_code == 204 and not response.content
    assert response.headers["cache-control"] == "no-store"
    cookie = response.headers["set-cookie"].lower()
    assert all(flag in cookie for flag in ("secure", "httponly", "samesite=strict", "path=/v1/providers"))
    assert (await api.get(base + "/me")).status_code == 403
    assert (await api.get(login, headers=headers)).json() == provider
    headers["X-MeshCompute-Provider"] = provider["id"]
    assert (await api.get(base + "/me", headers=headers)).json() == provider
    path = base + "/enrollments"
    for override, expected in [
        ({"Origin": "https://other.example"}, 403),
        ({"Sec-Fetch-Site": "cross-site"}, 403),
        ({"X-MeshCompute-Provider": str(uuid4())}, 401),
    ]:
        assert (await api.post(path, headers=headers | override)).status_code == expected
    assert (await api.get(path, headers=headers)).json() == []
    grant = (await api.post(path, headers=headers)).json()
    assert grant["token"] not in (await api.get(path, headers=headers)).text
    assert (await api.delete(path + "/" + grant["id"], headers=headers)).status_code == 204
    assert (await api.post(base + "/logout", headers=headers)).status_code == 204
    assert not api.cookies and (await api.get(base + "/devices", headers=headers)).status_code == 401
    print("PASS dashboard assets, protected cookie session, origin and account checks, cancellation and logout")

    sessions = [(await api.post(base + "/login", json=account)).json()["token"] for _ in range(2)]
    clients = [{"Authorization": "Bearer " + token} for token in sessions]
    rotate = base + "/password"
    passwords = dict(current_password=account["password"], new_password=secrets.token_urlsafe(24))
    bad = await api.post(rotate, headers=clients[0], json=dict(passwords, new_password="too-short"))
    assert bad.status_code == 422 and "too-short" not in bad.text and account["password"] not in bad.text
    wrong = dict(passwords, current_password=secrets.token_urlsafe(24))
    assert (await api.post(rotate, headers=clients[0], json=wrong)).status_code == 403
    changes = await asyncio.gather(*(api.post(rotate, headers=client, json=passwords) for client in clients))
    assert sorted(r.status_code for r in changes) == [204, 401]
    for client in clients:
        assert (await api.get(base + "/me", headers=client)).status_code == 401
    assert (await api.post(login, json=account, headers=headers)).status_code == 401
    account["password"] = passwords["new_password"]
    assert (await api.post(login, json=account, headers=headers)).status_code == 204
    assert (await api.post(base + "/logout", headers=headers)).status_code == 204
    print("PASS password verification, redaction, concurrent rotation and invalidation of all sessions")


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
        path = f"/v1/providers/devices/{first['id']}"

        def device():
            return lab.request("GET", path, headers=owner).json()

        def remote(action, **limits):
            payload = dict(version=device()["control"]["version"], action=action, **limits)
            record = lab.request("POST", path + "/controls", headers=owner, json=payload).json()
            assert record["status"] == "PENDING"
            until(lambda: device()["last_control"]["status"] == "APPLIED", f"{action} not applied", 25)
            assert device()["last_control"]["id"] == record["id"]

        remote("profiles", profiles=[])
        assert device()["execution_profiles"]["effective"] == [] and device()["state"] == "HEALTHY"
        blocked = dict(version=device()["control"]["version"], action="profiles", profiles=["sandboxed"])
        assert lab.client.post(path + "/controls", headers=owner, json=blocked).status_code == 409
        remote("profiles", profiles=["standard"])
        assert device()["execution_profiles"]["effective"] == ["standard"]
        print("PASS live profile restriction, local ceiling and restoration")
        remote("pause")
        assert control(h, first, "status")["participation"] == "PAUSED"
        remote("resume")
        job = h.submit("remote-stop", seconds=45)
        active = running(h, job)
        remote("drain")
        assert h.reserved(active) and device()["state"] == "DRAINING"
        remote("stop-all")
        until(lambda: h.attempt(job)["state"] == "PREEMPTED", "Remote stop did not preempt")
        assert not h.reserved(active) and device()["state"] == "PAUSED"
        assert h.api.get(f"/containers/meshcompute-{active['id']}/json").status_code == 404
        remote("resources", cpu=.75, memory_mb=192)
        assert device()["resources"]["cpu_contributed"] == .75
        remote("resume")
        until(lambda: h.job(job)["state"] == "SUCCEEDED", "Remote resume did not restart work", 65)
        print(f"PASS live {h.actual} dashboard controls, confirmed cleanup and retry")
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
    parser.add_argument("--browser", action="store_true", help="Also test the dashboard with Playwright and Chrome")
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
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as api:
            await dashboard(api)
        if args.browser:
            from local_test.dashboard import exercise_browser
            await exercise_browser(app, HEARTBEAT)
        if args.live:
            await asyncio.to_thread(live_revocation)
    finally:
        get_engine().dispose()
        with admin.begin() as db:
            db.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


if __name__ == "__main__":
    asyncio.run(main())
