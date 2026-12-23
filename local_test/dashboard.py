"""Optional Chrome smoke test inside the accounts lab's disposable schema."""
import asyncio
import secrets
import socket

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
        (await api.post(path, headers=auth, json=heartbeat)).raise_for_status()
        await expect(page.locator("dialog")).not_to_be_visible(timeout=12000)
        await expect(page.locator(".name strong")).to_have_text(worker["name"], timeout=12000)
        await expect(page.locator("#ram-usage")).to_have_text("50%")
        await page.click("#devices-list button")
        await expect(page.locator("dialog")).to_contain_text("Allocatable")
        await page.keyboard.press("Escape")
        await page.set_viewport_size({"width": 390, "height": 844})
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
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
