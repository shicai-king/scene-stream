"""Exercise lost replies, reconnects and four live tiles on an isolated local Mock hub."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import socket
import tempfile

from playwright.async_api import async_playwright, expect
import uvicorn

from longlive.rooms.app import create_app
from longlive.rooms.config import RoomConfig, Settings, WorkerConfig
from longlive.rooms.manager import RoomManager


@asynccontextmanager
async def local_demo():
    with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        settings = Settings(
            workers=[WorkerConfig(id=f"mock-{i}", width=320, height=192) for i in range(5)],
            rooms=[RoomConfig(id=f"demo-{i}", name=f"test {i}", initial_prompt="beach") for i in range(2)],
            room_store_path=str(Path(tmp) / "directory.json"),
            prompt_interval_s=.04,
            heartbeat_interval_s=1,
            # This exercises message ordering, not video throughput. Keep
            # four tiles from flooding Playwright's WebSocket event stream.
            media_fps=8,
        )
        manager = RoomManager(settings)
        server = uvicorn.Server(uvicorn.Config(create_app(settings, manager), log_level="warning"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(20):
                while not server.started or manager.capacity().active_sessions != 2:
                    if task.done():
                        raise RuntimeError("Local test hub did not start")
                    await asyncio.sleep(.05)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}", manager
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=20)


async def wait_for_viewers(manager, count):
    async with asyncio.timeout(10):
        while manager.performance().total_viewers != count:
            await asyncio.sleep(.05)


async def exercise(page, base, manager):
    # The page and the service belong to this test. Closing the browser's own
    # connection must never stop a source or the other viewer.
    await page.add_init_script("""const NativeSocket = window.WebSocket;
        window.WebSocket = class extends NativeSocket {
            constructor(...args) { super(...args); window.testViewer = this; }
        };""")
    await page.goto(base)
    await page.wait_for_function("Number(document.querySelector('#video-canvas').dataset.renderedFrames)>=3")
    peer = await page.context.new_page()
    await peer.goto(base)
    await peer.wait_for_function("Number(document.querySelector('#video-canvas').dataset.renderedFrames)>=3")
    room = manager.room("demo-0")
    before, source = room.frame_seq, room.source
    await page.evaluate("window.testViewer.close()")
    await page.locator("#retry-connection").click(timeout=1500)
    await page.wait_for_function(
        "n=>Number(document.querySelector('#video-canvas').dataset.frameSeq)>n", arg=before
    )
    await peer.wait_for_function(
        "n=>Number(document.querySelector('#video-canvas').dataset.frameSeq)>n", arg=before
    )
    await wait_for_viewers(manager, 2)
    assert room.source is source and room.state == "LIVE"
    await peer.close()
    await wait_for_viewers(manager, 1)

    # A draft left in one room must not appear in another room's form.
    await page.fill("#prompt-input", "room specific")
    await page.locator('.room-item[data-room-id="demo-1"]').click()
    await expect(page.locator("#prompt-input")).to_have_value("")
    await page.locator('.room-item[data-room-id="demo-0"]').click()
    await expect(page.locator("#prompt-input")).to_have_value("room specific")
    await page.wait_for_function("Number(document.querySelector('#video-canvas').dataset.renderedFrames)>=3")

    # Deliver the final socket status before releasing the older POST reply.
    async def late_post(route):
        response = await route.fetch()
        assert response.status == 202
        await page.locator(".message-status.sent").wait_for(timeout=5000)
        await route.fulfill(response=response)

    await page.route("**/demo-0/prompts", late_post)
    await page.fill("#prompt-input", "turtle")
    # Start the UI assertion only after the deliberately withheld reply has
    # reached the browser. The network hook still verifies socket-first order.
    async with page.expect_response("**/demo-0/prompts", timeout=60_000) as reply:
        await page.click("#send-prompt")
    assert (await reply.value).status == 202
    await expect(page.locator("#prompt-input")).to_have_value("")
    terminal = await page.locator(".message-status.sent").count() == 1
    await page.unroute("**/demo-0/prompts", late_post)

    # Lose the first reply AFTER the server has accepted the creation.
    attempts = []

    async def lost_reply(route):
        response = await route.fetch()
        attempts.append((route.request.headers["idempotency-key"], response.status))
        if len(attempts) == 1:
            await route.abort()
        else:
            await route.fulfill(response=response)

    await page.route("**/api/v1/rooms", lost_reply)
    await page.click("#new-room")
    await page.fill('#create-form [name="name"]', "example")
    await page.fill('#create-form [name="initial_prompt"]', "coral")
    submit = page.locator('#create-form button[type="submit"]')
    await submit.click()
    await expect(submit).to_be_enabled()
    await submit.click()
    await expect(page.locator("#create-dialog")).not_to_be_visible()
    print("Prompt status stayed terminal:", terminal, "Create statuses:", [a[1] for a in attempts], flush=True)
    assert terminal, "Late HTTP reply replaced a terminal status"
    assert [a[1] for a in attempts] == [201, 200] and attempts[0][0] == attempts[1][0]
    assert len(manager.rooms) == 3
    await page.unroute("**/api/v1/rooms", lost_reply)
    for i in range(2):
        response = await page.request.post(
            base + "/api/v1/rooms", headers={"Idempotency-Key": f"new-{i}"},
            data={"name": f"extra {i}", "initial_prompt": "sea"},
        )
        assert response.status == 201
    await page.reload()
    await expect(page.locator(".room-item")).to_have_count(5)
    await page.locator("#nav-wall").click()
    boxes = page.locator("#wall-picker input")
    await expect(boxes).to_have_count(5)
    await boxes.nth(2).check()
    await boxes.nth(3).check()
    await expect(boxes.nth(4)).to_be_disabled()
    await page.wait_for_function("""() => {
        const tiles = [...document.querySelectorAll('.wall-canvas')];
        return tiles.length === 4 && tiles.every(t => Number(t.dataset.renderedFrames) >= 3);
    }""")
    await wait_for_viewers(manager, 4)
    assert manager.capacity().active_sessions == 5
    # A wall tile must also remember delivery if its submit reply arrives
    # late and the optional history lookup cannot reach the server.
    tile = page.locator('.wall-tile[data-room-id="demo-0"]')
    other = page.locator('.wall-tile[data-room-id="demo-1"]')

    async def late_tile_post(route):
        response = await route.fetch()
        assert response.status == 202
        await expect(tile.locator(".wall-current")).to_contain_text("reef test")
        await route.fulfill(response=response)

    async def unavailable_history(route):
        await route.abort()

    await page.route("**/demo-0/prompts", late_tile_post)
    await page.route("**/demo-0/history**", unavailable_history)
    await tile.locator("textarea").fill("reef test")
    async with page.expect_response("**/demo-0/prompts", timeout=60_000) as reply:
        await tile.locator('button[type="submit"]').click()
    assert (await reply.value).status == 202
    await expect(tile.locator("textarea")).to_have_value("")
    await expect(tile.locator('button[type="submit"]')).to_be_enabled()
    await expect(tile).to_contain_text("已投递", timeout=2500)
    await expect(other).not_to_contain_text("reef test")
    await page.unroute("**/demo-0/prompts", late_tile_post)
    await page.unroute("**/demo-0/history**", unavailable_history)
    await page.set_viewport_size({"width": 390, "height": 844})
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    await page.click("#nav-monitor")
    await wait_for_viewers(manager, 0)
    assert manager.capacity().active_sessions == 5
    print("PASS: manual reconnect, late status in both views, idempotent create retry, four live tiles, monitor cleanup.")


async def main(browser_path):
    async with local_demo() as (base, manager), async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=browser_path, args=["--disable-gpu"])
        try:
            context = await browser.new_context(viewport={"width": 1440, "height": 960})
            page = await context.new_page()
            page.set_default_timeout(10000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await exercise(page, base, manager)
            assert not errors, errors
        finally:
            await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser")
    asyncio.run(main(parser.parse_args().browser))
