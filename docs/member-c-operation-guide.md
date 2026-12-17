# Member C — system monitoring, multi-room viewer and browser capture

## Run

The existing Docker and local Mock start commands are unchanged. No GPU or additional frontend/runtime dependency is needed for these features.

```bash
docker compose up --build -d
```

Open http://127.0.0.1:8080 and use the top navigation: **直播**, **多房间**, **系统监控**, **素材库**.

- **多房间** defaults to two rooms (live rooms first), and supports selecting up to four directory entries. Each tile is a normal independent viewer of an existing source and has its own prompt input and connection. Opening a tile does not start generation. Switch to another workspace or deselect a tile to close only its viewer connection. A tile's “已投递” status still does not confirm visual adoption.
- **系统监控** fetches `GET /api/v1/metrics` every two seconds while open, keeps at most 300 samples in browser memory, and shows per-room capacity, source/relay/viewer rates, first-frame time and prompt outcomes. Select a room for its most recent 30 FPS samples. The monitoring page does not open video WebSockets. The CSV includes timestamps, backend type, states and numeric statistics, with no raw prompt text or nickname. Download before reloading or replacing the service; samples are not durable, and a detected service restart clears the previous samples. A stopped room has unavailable rates rather than a claim of ongoing FPS.
- **直播**: the screenshot button saves the current decoded canvas as PNG. Start recording and then end recording to download the silent browser canvas as WebM or MP4 depending on support. Recording ends when the room/stream changes or after 120 seconds (also stops near 64 MiB). Canvas recording does not capture the separate HTML danmaku overlay, GPU raw output, or audio. If the browser lacks Canvas `captureStream()`/MediaRecorder support, use screenshots or try Chromium. Keep the recording page visible, since background tabs may be throttled.

- **素材库**: captured files are also stored in IndexedDB for the browser and current origin. They are not uploaded or synced between devices, profiles, or different host/port combinations. Search by room/file name, filter by screenshot/video, preview, download again, or delete a local copy. The local catalog is capped at 60 items and 256 MiB including thumbnails; browser quota/eviction can be more restrictive. If the catalog cannot save, the original browser download remains available. Clearing site data or private-browsing sessions may remove these captures; always download important assets. Do not close the page until recording and saving finish.
- The room directory has text and state filters and uses a recent video thumbnail only for rooms viewed in this tab. The thumbnail is memory-only; it does not add viewer connections. The wall supports auto and single-column layouts (double-column is responsive on wide displays). The monitor summarizes resource state and prompt outcomes visually.
- A directory write failure no longer marks an unsaved room as persisted. A future successful directory write includes previously unsaved rooms; configured rooms are not added to the saved directory.

## Metric definitions

| Metric | Meaning |
| --- | --- |
| Live / configured instances | Count of LIVE rooms / length of the configured-slot list, including quarantined instances in the denominator |
| Online viewing connections | WebSocket viewer connections, not unique people |
| Source FPS | Existing upstream WebRTC frame receipt estimate; **not the model generation FPS** |
| Relay FPS | Rate of recently relayed JPEG packets in a bounded five-second window (zero when fewer than two recent packets). This is before individual viewer delivery. |
| Viewer render mean FPS | Mean of recent client-reported rendered-frame rate estimates, calculated from render-count differences and server monotonic receipt times; missing data is null. This is not a precise one-way latency measure. |
| First-frame ms | Room start to first JPEG callback at the hub; for stopped rooms this is the previous run until a new one starts |
| Prompt outcomes | Per-room counters since hub process start, unaffected by the bounded conversation history; idempotent retries do not recount. Pending counts are accepted messages not yet assigned a terminal outcome. |
| Send latency mean / p95 | Accepted to upstream data-channel send completion on the hub monotonic clock, over at most the latest 256 successful sends. This does not measure visual response. |

A room uses the same generation source whether it has one viewer or several. The monitor and wall do not change generation capacity, worker isolation, prompt ordering or model settings. The monitor is observational, not an operator control API. Do not expose the unauthenticated classroom demo to the public Internet.

## Validation

```bash
uv sync --frozen
uv run pytest -q
npm ci
npm run build
```

With the isolated two-room **Mock** Docker service running, use the following browser check (it submits an explicit diagnostic prompt to one Mock room and creates ignored artifacts; run only without other viewers):

```bash
uv run playwright install chromium
uv run python scripts/browser_operations_smoke.py --url http://127.0.0.1:8080
```

The existing `scripts/browser_smoke.py` remains suitable for the single-room viewer flows. The new check covers two distinct tiles without new generation sessions, room-targeted prompt isolation, viewer cleanup on navigation, CSV field separation, responsive monitoring width, screenshot, supported recording, search, local media preview, persistence after reload and deletion in an isolated browser context. It is **not** a Level 2 or Level 3 GPU validation. Genuine model-output FPS, GPU memory and cross-host latency require separate measurements in the target GPU environment.
