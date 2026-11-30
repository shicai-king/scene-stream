# Viewer experience interaction validation

## Retest procedure

After the pinned frontend and Python dependencies are available, run `npm ci`, `npm run build`, and `.venv/bin/python -m pytest -q`. Start the local Mock app using `PORT=18080 bash scripts/dev_mock.sh`, then run `.venv/bin/python scripts/browser_smoke.py --url http://127.0.0.1:18080`.

The browser pass should confirm two viewers receive the same frames and prompt statuses, a viewer switching rooms leaves the other viewer's room advancing, danmaku toggling stays local, and the new waiting and prompt-status copy is visible. For manual retry, interrupt only the test browser's WebSocket in a controlled local test, confirm automatic recovery and the **立即重连画面** control, then click it and confirm that the room's generation state and other viewer are unaffected.

Level 2 and Level 3 require the actual pinned Scope configuration and separately authorized GPU hosts. No such tests were run for this UI patch.
