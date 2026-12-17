"""Multi-stream UI smoke test. Run against an isolated two-room Mock demo only."""
import argparse
import asyncio
import csv
import io
from pathlib import Path
import uuid

from playwright.async_api import async_playwright


async def run(args):
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, **({'executable_path': args.browser} if args.browser else {}))
        context = await browser.new_context(viewport={'width': 1440, 'height': 960}, accept_downloads=True)
        page = await context.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        await page.goto(args.url)
        await page.wait_for_function("Number(document.querySelector('#video-canvas').dataset.renderedFrames) >= 3", timeout=args.timeout*1000)
        capacity = await (await context.request.get(args.url+'/api/v1/capacity')).json()
        assert capacity['active_sessions'] == 2, 'Start exactly two Mock rooms before this smoke test.'
        await page.locator('#room-search').fill('no-matching-room-' + uuid.uuid4().hex)
        assert await page.locator('#room-list .room-item').count() == 0
        await page.locator('#room-search').clear()
        assert await page.locator('#room-list .room-item').count() >= 2
        await page.locator('#nav-wall').click()
        await page.wait_for_function("Array.from(document.querySelectorAll('.wall-canvas')).length===2 && Array.from(document.querySelectorAll('.wall-canvas')).every(c=>Number(c.dataset.renderedFrames)>=3)", timeout=args.timeout*1000)
        tiles = page.locator('.wall-tile')
        room_ids = [await tiles.nth(i).get_attribute('data-room-id') for i in range(2)]
        assert len(set(room_ids)) == 2
        capacity_after = await (await context.request.get(args.url+'/api/v1/capacity')).json()
        assert capacity_after['active_sessions'] == capacity['active_sessions']
        text = f'Multi-stream smoke {uuid.uuid4().hex[:8]}'
        await tiles.first.locator('textarea').fill(text)
        await tiles.first.locator('button[type=submit]').click()
        await tiles.first.locator('.wall-current').filter(has_text=text).wait_for(timeout=10000)
        histories = [await (await context.request.get(args.url+f'/api/v1/rooms/{rid}/history')).json() for rid in room_ids]
        assert any(m['text']==text for m in histories[0]) and all(m['text']!=text for m in histories[1])
        await page.screenshot(path=str(output/'wall.png'),full_page=True)
        await page.locator('#nav-monitor').click()
        await page.locator('#monitor-rows tr').first.wait_for(timeout=10000)
        await page.wait_for_function("document.querySelector('#monitor-viewers').textContent==='0'",timeout=15000)
        await page.wait_for_function("Number(document.querySelector('#monitor-count').textContent.match(/\\d+/)[0])>=2",timeout=15000)
        async with page.expect_download() as pending:
            await page.locator('#monitor-export').click()
        exported = await pending.value
        path=output/'metrics.csv';await exported.save_as(path)
        rows=list(csv.DictReader(io.StringIO(path.read_text(encoding='utf-8-sig'))))
        assert {r['room_id'] for r in rows}==set(room_ids)
        assert all(r['backend']=='mock' for r in rows)
        assert {'source_fps','relay_fps','viewer_render_fps_mean','send_latency_p95_ms'} <= rows[0].keys()
        assert text not in path.read_text(), 'CSV must not include raw prompt text.'
        await page.screenshot(path=str(output/'monitor.png'),full_page=True)
        await page.set_viewport_size({'width':390,'height':844})
        assert await page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), 'Monitor horizontal overflow'
        await page.set_viewport_size({'width':1440,'height':960})
        await page.locator('#nav-live').click()
        await page.wait_for_function("!document.querySelector('#capture-frame').disabled",timeout=args.timeout*1000)
        async with page.expect_download() as pending:
            await page.locator('#capture-frame').click()
        shot=await pending.value;await shot.save_as(output/shot.suggested_filename)
        raw=(output/shot.suggested_filename).read_bytes();assert raw.startswith(b'\x89PNG')
        recorded = await page.locator('#record-video').is_enabled()
        if recorded:
            await page.locator('#record-video').click()
            await page.wait_for_function("document.querySelector('#record-video').dataset.recording==='true'")
            await page.wait_for_timeout(1500)
            async with page.expect_download() as pending:
                await page.locator('#record-video').click()
            video=await pending.value;await video.save_as(output/video.suggested_filename)
            assert (output/video.suggested_filename).stat().st_size>0
        else:
            print('Video recording unavailable in this browser; verify manually with a supported browser.')
        await page.locator('#nav-library').click()
        expected = 2 if recorded else 1
        await page.wait_for_function("expected => document.querySelectorAll('.asset-card').length === expected", arg=expected, timeout=15000)
        await page.locator('#library-filter').select_option('image')
        assert await page.locator('.asset-card').count() == 1
        await page.locator('.asset-visual').first.click()
        await page.locator('#preview-media img').wait_for()
        await page.locator('#library-close').click()
        await page.locator('#library-filter').select_option('all')
        await page.screenshot(path=str(output/'library.png'),full_page=True)
        await page.reload()
        await page.locator('#nav-library').click()
        await page.wait_for_function("expected => document.querySelectorAll('.asset-card').length === expected", arg=expected, timeout=15000)
        await page.set_viewport_size({'width':390,'height':844})
        assert await page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), 'Library horizontal overflow'
        # This context contains only test-generated captures.
        page.once('dialog', lambda dialog: dialog.accept())
        await page.locator('.asset-actions .danger-button').first.click()
        await page.wait_for_function("expected => document.querySelectorAll('.asset-card').length === expected", arg=expected-1, timeout=15000)
        assert not errors, errors
        print('PASS: room search, multi-room playback, prompt isolation, viewer cleanup, metrics CSV, capture, media preview, persistence and deletion.')
        await browser.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url',default='http://127.0.0.1:8080')
    parser.add_argument('--browser',default=None)
    parser.add_argument('--timeout',type=int,default=120)
    parser.add_argument('--output',default='artifacts/demo-browser')
    asyncio.run(run(parser.parse_args()))
