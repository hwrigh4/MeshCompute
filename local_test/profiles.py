"""Real transactions, simulated capabilities in the isolated accounts lab."""
import asyncio
from uuid import uuid4

from sqlalchemy import text

from controller.database import get_engine
from controller.services.recovery import recover_expired


async def exercise_profiles(api, call, heartbeat, device, owner, current, legacy):
    both = ["standard", "sandboxed"]
    job = dict(name="profile", runtime="container", command=["true"], image="example",
               resources=dict(cpu=.5, memory_mb=128), timeout_seconds=10, max_attempts=2)
    policy = dict(version=str(uuid4()), local_hold=False, cpu_limit=1, memory_limit_mb=256,
                  local_profiles=both)

    async def advertise(permitted):
        policy["version"] = str(uuid4())
        profiles = dict(engine="podman", rootless=True, supported=both, permitted=permitted, effective=permitted)
        return await call("POST", current[0]+"/heartbeat", 200, current[1],
                          dict(heartbeat, control=policy, execution_profiles=profiles))

    async def claim(worker, profiles=None, expected=200):
        payload = dict(execution_profiles=profiles) if profiles is not None else None
        return await call("POST", worker[0]+"/claim", expected, worker[1], payload)

    async def finish(worker, assignment, success=True):
        sandbox = assignment["execution_profile"] == "sandboxed"
        route = worker[0]+"/attempts/"+assignment["attempt_id"]
        start = dict(container_engine="podman", actual_profile=assignment["execution_profile"],
                     oci_runtime="runsc" if sandbox else "crun")
        if sandbox:
            await call("POST", route+"/start", 409, worker[1], dict(container_engine="podman"))
            await call("POST", route+"/start", 409, worker[1], dict(start, oci_runtime="crun"))
        view = await call("POST", route+"/start", 200, worker[1], start)
        assert view["requested_profile"] == view["actual_profile"] == assignment["execution_profile"]
        assert view["oci_runtime"] == start["oci_runtime"]
        outcome = dict(state="SUCCEEDED", exit_code=0) if success else dict(state="PREEMPTED", failure_reason="PROVIDER_PREEMPTED")
        await call("POST", route+"/result", 200, worker[1], dict(outcome, container_engine="podman"))

    for bad in (dict(execution_profile="custom"), dict(oci_runtime="/usr/bin/runsc"), dict(runtime_flags=["--debug"])):
        await call("POST", "jobs", 422, payload=job | bad)
    first = await call("POST", "jobs", 201, payload=dict(job, execution_profile="sandboxed"))
    second = await call("POST", "jobs", 201, payload=job)
    assert second["execution_profile"] == "standard"
    await advertise([])
    await claim(current, both, 204)
    policy["local_profiles"] = ["standard"]
    await advertise(["standard"])
    await call("POST", device+"/controls", 409, owner,
               dict(action="profiles", profiles=both, version=policy["version"]))
    assigned = await claim(current, both)
    assert assigned["job_id"] == second["id"]
    await finish(current, assigned)
    await claim(legacy, expected=204)
    await claim(legacy, both, 204)
    policy["local_profiles"] = both
    await advertise(["sandboxed"])
    await claim(current, expected=204)  # legacy claim even with a modern heartbeat
    assigned = await claim(current, both)
    assert assigned["job_id"] == first["id"]
    await finish(current, assigned, success=False)
    await advertise(both)
    third = await call("POST", "jobs", 201, payload=job)
    standard, sandbox = await asyncio.gather(claim(current, ["standard"]), claim(current, ["sandboxed"]))
    assert (standard["job_id"], sandbox["job_id"]) == (third["id"], first["id"])
    await claim(current, both, 204)
    inventory = await call("GET", device, 200, owner)
    assert inventory["resources"]["cpu_reserved"] == 1 and inventory["resources"]["memory_reserved_mb"] == 256
    await finish(current, standard)
    with get_engine().begin() as db:
        db.execute(text("UPDATE job_attempts SET lease_expires_at=clock_timestamp() WHERE id=:id"),
                   {"id": sandbox["attempt_id"]})
    assert recover_expired() == 1
    assert (await call("GET", "attempts/"+sandbox["attempt_id"], 200))["state"] == "LOST"
    inventory = await call("GET", device, 200, owner)
    assert inventory["resources"]["cpu_reserved"] == inventory["resources"]["memory_reserved_mb"] == 0
    metrics = (await api.get("/metrics")).text
    assert 'meshcompute_sandbox_available_cpu 1.0' in metrics and 'execution_profile="sandboxed"' in metrics
    # An old heartbeat must clear a newer profile report.
    await call("POST", current[0]+"/heartbeat", 200, current[1], heartbeat)
    assert (await call("GET", device, 200, owner))["execution_profiles"] is None
    print("PASS four profile combinations, legacy fences, skip, concurrent claims, preemption, expiry and ledger")
