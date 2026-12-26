"""Optional Chrome smoke test inside the accounts lab's disposable schema."""
import asyncio
import secrets
import socket
from uuid import uuid4

import httpx
from playwright.async_api import async_playwright, expect
import uvicorn


async def exercise_browser(app, heartbeat):
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        raise RuntimeError("Test controller failed to start")
                    await asyncio.sleep(.05)
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(channel="chrome")
                try:
                    await smoke(await browser.new_page(), url, heartbeat)
                finally:
                    await browser.close()
        finally:
            server.should_exit = True
            await task


async def smoke(page, url, heartbeat):
    errors = []
    page.on("pageerror", lambda error: errors.append(error))
    await page.goto(url)
    password = secrets.token_urlsafe(24)
    await page.click("#mode")
    await page.fill("#username", "browser-test")
    await page.fill("#password", password)
    await page.fill("#confirmation", password)
    await page.click("#submit")
    await page.wait_for_selector("#sync.live")
    await page.reload()
    await page.wait_for_selector("#sync.live")
    await page.click("#enroll")
    await page.click("dialog .primary")
    token = await page.locator("dialog input").input_value()

    async with httpx.AsyncClient(base_url=url, trust_env=False) as api:
        worker = (await api.post("/v1/workers/enroll", headers={"Authorization": "Bearer " + token},
                                 json=dict(name="browser <b>worker</b>", agent_version="0.1.0"))).raise_for_status().json()
        path = f"/v1/workers/{worker['id']}/heartbeat"
        auth = {"Authorization": "Bearer " + worker["token"]}
        policy = dict(version=str(uuid4()), local_hold=False, cpu_limit=1, memory_limit_mb=256)

        policy["local_profiles"] = ["standard", "sandboxed"]
        profiles = dict(engine="podman", rootless=True, supported=["standard"], permitted=["standard"],
                        effective=["standard"], diagnostics=dict(sandboxed="Missing runsc."))

        async def beat(**fields):
            body = dict(heartbeat, control=policy, execution_profiles=profiles) | fields
            return (await api.post(path, headers=auth, json=body)).raise_for_status().json()["control_request"]

        assert await beat() is None
        await expect(page.locator("dialog")).not_to_be_visible(timeout=12000)
        await expect(page.locator(".name strong")).to_have_text(worker["name"], timeout=12000)
        await expect(page.locator("#ram-usage")).to_have_text("50%")
        await page.click("#devices-list button")
        await expect(page.locator("dialog")).to_contain_text("Allocatable")
        standard = page.locator('[data-control="profile-standard"]')
        sandbox = page.locator('[data-control="profile-sandboxed"]')
        await expect(sandbox).to_be_disabled()
        await expect(sandbox).to_have_attribute("aria-checked", "false")
        await expect(page.locator(".profiles")).to_contain_text("Missing runsc.")
        await standard.click()
        await expect(standard).to_be_disabled()
        await expect(standard).to_have_attribute("aria-checked", "true")
        change = await beat()
        assert change["action"] == "profiles" and change["profiles"] == []
        policy["version"] = str(uuid4())
        profiles.update(permitted=[], effective=[], supported=["standard", "sandboxed"], diagnostics={})
        await beat(control_result=dict(id=change["id"], status="APPLIED"))
        await expect(standard).to_have_attribute("aria-checked", "false", timeout=12000)
        await sandbox.click()
        await expect(sandbox).to_be_disabled()
        change = await beat()
        assert change["profiles"] == ["sandboxed"]
        policy["version"] = str(uuid4())
        profiles.update(permitted=["sandboxed"], effective=["sandboxed"])
        await beat(control_result=dict(id=change["id"], status="APPLIED"))
        await expect(sandbox).to_have_attribute("aria-checked", "true", timeout=12000)
        print("PASS independent profile switches, unsupported, pending and confirmed states")
        await page.click('[data-control="pause"]')
        await expect(page.locator(".outcome")).to_contain_text("Waiting for worker")
        await expect(page.locator('[data-control="pause"]')).to_be_disabled()
        pause = await beat()
        assert pause["action"] == "pause"
        policy["version"] = str(uuid4())
        assert not await beat(state="PAUSED", control_result=dict(id=pause["id"], status="APPLIED"))
        await expect(page.locator(".outcome")).to_contain_text("Applied", timeout=12000)
        await expect(page.locator('[data-control="resume"]')).to_be_enabled()
        await page.set_viewport_size({"width": 390, "height": 844})
        assert await page.evaluate("""document.documentElement.scrollWidth <= innerWidth &&
            document.querySelector("dialog").scrollWidth <= document.querySelector("dialog").clientWidth""")
        await page.click('[data-control="stop-all"]')
        await expect(page.locator("dialog")).to_contain_text("Stop all work?")
        await page.get_by_role("button", name="Cancel", exact=True).click()
        assert not await beat(state="PAUSED")
        await page.click('[data-control="resources"]')
        await page.fill("#cpu-limit", "1.5")
        assert not await page.locator("#limit-form").evaluate("form => form.checkValidity()")
        await page.fill("#cpu-limit", "0.5")
        await page.fill("#memory-limit", "128")
        await page.click("dialog .primary")
        await expect(page.locator(".outcome")).to_contain_text("Waiting for worker")
        limits = await beat(state="PAUSED")
        assert (limits["action"], limits["cpu"], limits["memory_mb"]) == ("resources", .5, 128)
        policy.update(version=str(uuid4()), local_hold=True)
        await beat(state="PAUSED", control_result=dict(id=limits["id"], status="REJECTED"))
        await expect(page.locator(".controls")).to_contain_text("locked locally", timeout=12000)
        await expect(page.locator('[data-control="resume"]')).to_have_count(0)
        await page.keyboard.press("Escape")
        print("PASS dashboard pause, acknowledgement, stop confirmation, mobile limits and local override")
        await page.click('nav a[href="#credentials"]')
        await page.click("#keys button")
        await page.click("dialog .danger")
        await page.wait_for_selector("#keys .REVOKED")
        assert (await api.post(path, headers=auth, json=heartbeat)).status_code == 401

    await page.click("#password-change")
    updated = secrets.token_urlsafe(24)
    await page.fill("#current", password)
    await page.fill("#new", updated)
    await page.fill("#confirm", updated)
    await page.click("dialog .primary")
    await page.wait_for_selector("#login")
    await page.fill("#username", "browser-test")
    await page.fill("#password", updated)
    await page.click("#submit")
    await page.wait_for_selector("#keys .REVOKED")
    await page.click("#logout")
    await page.wait_for_selector("#login")
    assert not await page.context.cookies()
    assert not errors, errors
    print("PASS Chrome signup, reload, enrollment, live telemetry, mobile revocation, password change and logout")
