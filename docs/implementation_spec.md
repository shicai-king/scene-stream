# Runtime contract for optional streaming demos

The [shared-model server](../longlive/serving/shared.py) and the independent Scope deployment share the room API. The [paired comparison](../demo/compare/README.md) runs as a separate experiment.

## User experience

- A sidebar lists rooms; selecting a room joins its existing stream.
- The room's viewers see the same generated content, with normal network timing differences.
- Anyone able to access this private demo may submit a prompt and nickname. Every accepted prompt appears in the room's chat and optional moving danmaku overlay.
- Default configuration starts two rooms. Worker count and optional generation limit are configurable. Viewing a room consumes no new generation slot.
- The newest unsent prompt replaces the previous pending prompt. A single server-side data channel sends the selected prompt to the model. Already-sent prompts cannot be reliably revoked.
- Switching rooms or closing a browser only closes that viewer connection. Rooms continue until explicitly stopped or an upstream failure triggers cleanup.
- The multi-room workspace opens up to four ordinary viewer connections and never allocates workers itself. The monitoring workspace uses HTTP metrics only. The optional snapshot button downloads the current canvas as a PNG.
- This local demonstration assumes trusted viewers. Live prompts, history and viewer state are bounded and held in memory.
- The independent deployment stores a durable directory entry for rooms created through the API (ID, display name, color, initial prompt) under `ROOM_STORE_PATH` (default `data/rooms.json`). After a restart the entry is listed again in `STOPPED` state and can be started explicitly. Restoring the directory does **not** restore video generation, the last sent prompt, viewers or prompt history. Configured rooms still auto-start; restored rooms do not.

## Architecture

```text
Browser → HTTP and WebSocket → room manager
                                  ├─ shared process → local socket pair → one GPU for two streams
                                  ├─ independent processes → private WebRTC → one GPU per worker
                                  └─ simulated media → local WebRTC → diagnostic track
```

In shared mode the parent starts one owned model process. Each room is bound to one generation session. The first block has nine frames. Later blocks add twelve frames to a queue that can hold at most 36. The parent checks the returned session IDs, generation position and frame counts. Source state is retired only after the child confirms cleanup. A failure of the shared process can affect all of its streams. Each launch gets a private directory with its own room store.

In independent mode the hub receives one upstream video track over the private Docker network. The pinned Scope pipeline connects text generation to an explicit output sink so that generation can proceed without a camera. The hub encodes frames as JPEGs for viewers.

Both modes share one source per room. A viewer receives the latest available packet, with no independent backlog. Browser display rate, hub receive rate and raw model output rate must be measured separately.

## Objects and states

- Room: stable ID, display name, configured initial prompt, current sent prompt, event sequence and bounded history. `persisted` marks an entry restored from or written to the room store; it says nothing about generation state.
- Worker: one generation slot; `FREE → RESERVED → BUSY → RESETTING → FREE`; unverified cleanup leads to `QUARANTINED`. A quarantine keeps a machine-readable reason (`reset_unverified`, `startup_probe_failed`, `source_init_failed`) that `/api/v1/capacity` exposes with the slot state and how long it has been in that state.
- Viewer: one WebSocket, bounded event queue, replaceable latest frame and independent heartbeat lease.
- Room state: `STOPPED → STARTING → LIVE → CLOSING → STOPPED`; startup/media/recovery failure ends in `FAILED`.
- Prompt status: `accepted → sent / superseded / expired / failed`. `sent` only reports successful upstream channel enqueue.

The manager runs in exactly one Uvicorn process. Allocation, create-idempotency and prompt ordering are serialized with an asyncio lock. Each callback verifies it still belongs to the bound source. Startup tasks are cancelled and awaited before recovery completes.

## HTTP and stream contracts

`api/openapi.yaml` is exported from the actual application and checked by tests. Public endpoints operate on rooms, not Scope session IDs. Worker addresses and private Scope IDs are not returned.

- Create requires an `Idempotency-Key`; same content replays with 200, new creation returns 201, conflicting content returns 409. The create-key mapping for saved rooms is written to the room store on a best-effort basis, so the same key can replay after a restart while the store is intact. Prompt idempotency remains in memory.
- Sending a prompt requires `(client_id, message_id)` for idempotency; the server assigns the room's ordering sequence. Retries never re-broadcast or resurrect superseded messages.
- The current manager retains up to 4096 create keys and 2048 prompt idempotency entries per room. Persistent storage does not promise exactly-once processing if a write fails or the store is lost.
- Stop returns 202 while cleanup proceeds. Poll room state for completion. Repeating stop does not free resources twice.
- `GET /api/v1/metrics` returns a read-only process-lifetime performance snapshot: recent source/relay/viewer render rates, room startup time, viewer connections and prompt outcomes. No raw prompts or nicknames are included. Exported browser CSV sampling is bounded; reported rates are not model-output FPS.
- Capacity counts generation slots; viewers are tracked separately. Full generation capacity returns 429 while existing rooms remain viewable. `/api/v1/capacity` also reports `free_slots`, a machine-readable `reject_reason` (`ALL_IN_USE`, `RECLAIMING`, `DEGRADED`, `ALL_QUARANTINED`, `GENERATION_LIMIT`, `POOL_LIMIT`, `SHUTTING_DOWN`, `NO_WORKERS`) and one bounded slot entry per generation instance with state, occupying room, reason and elapsed state time. Slot entries never include worker addresses or private Scope IDs. A free worker may be unavailable for new generation. During shutdown the available count is zero.
- An optional memory check can restrict new starts in a shared model process. The owner supplies measured memory peaks for successive room counts and fresh local readings to `RoomAdmission`. Without fresh readings, or when capacity cannot cover another room, `POOL_LIMIT` explains the restriction. Reservations, cleanup and quarantined instances consume this budget. Existing viewers and streams continue. The default independent Scope processes do not enable this check. There is no public endpoint for sending readings.
- A calibrated shared pool may also supply a playback target and `PlaybackWindow` observations. The monitor covers every active source and includes the current frame gap, time waiting on unresolved prompts and buffer loss. Below 97.5% of target, gaps over 500 ms, updates over 2.5 s, missed updates, loss of more than one 12-frame block, stale windows or a mismatch in running room count close new admission. After a change of room count, wait for three fresh healthy window ends by default. At most one extra start is allowed before observing the new count. Empty pools can start one room after healthy, fresh idle observations. The memory and cleanup limits still apply.
- Lists use limit/cursor pagination. The demo UI can display the configured directory of up to 100 rooms; the server default maximum is 100 rooms.
- WebSocket protocol is specified in `docs/stream-protocol.md`.

## Recovery and ownership

Mock uses a real pair of aiortc peers and a generated diagnostic track. Closing both peers and stopping the track clears source state; injected reset failure quarantines the worker.

Managed Scope containers run `deploy/supervisor.py`, which owns exactly one child process. Recovery closes the upstream peer, attempts the documented Scope session DELETE, replaces the owned process, checks the new generation token and HTTP health, then reloads the pipeline before releasing the slot. A 204 DELETE or healthy HTTP endpoint alone does not prove history was cleared.

An opt-in managed worker with `reuse_clean_process: true` may pass a verified unused process to the next reservation. The manager holds the one-time ticket only in memory. A new offer consumes it in the owned child before any asynchronous operation. The supervisor generation, dedicated addresses, model settings, loaded status, absence of intervening use and a 120-second local expiry are checked. With a known unused child and expired or changed configuration, perform the normal reset and reload. If ownership cannot be verified, quarantine the slot. No client or room can request this shortcut. The default remains a new process and pipeline load on each managed start.

The hub never mounts the Docker socket. The supervisor never accepts a client PID or shell command. External Scope endpoints without an owned supervisor are usable only under the operator's clean-start responsibility and are quarantined after use; no safe external reset is currently implemented.

Room-directory persistence is deliberately separate from worker recovery. The store holds room entries and up to 4,096 matching create records. Restart restores the directory only. A single background writer takes a snapshot and uses a temporary file followed by an atomic replace. New creates during a write share the next save. File I/O runs outside the manager lock. Cancelling a request does not cancel that writer. A missing directory starts empty. Invalid or unwritable storage cannot block admission or playback in other rooms. An unsupported file version is left untouched. See `persisted` for the latest known save result.

Separate settings control viewer heartbeats/lease, connection deadline, first-frame deadline, media-stall detection, reset RPC, process startup, and pipeline readiness. Heartbeats cannot extend an upstream connection deadline. Media-stall detection applies to LIVE sources even if the browser continues heartbeats.

The upstream connection deadline starts after model loading and covers ICE gathering, the offer exchange, remote description and parameter-channel opening as one cumulative budget. First-frame waiting starts afterward with its independent limit. Room startup can therefore include a separate, longer model-loading phase.

## Validation boundaries

- Level 1 covers software tests, state transitions, bounded resources, recovery, browser interaction and simulated transport.
- Level 2 requires a real single-stream run with actual model output. A sent prompt confirms transport only. Use separate image checks to assess the scene.
- Level 3 requires concurrent real streams. Report the device and process layout, active streams, viewers, per-stream rates and any observed failure behavior. Distinguish shared and independent worker configurations.

`scripts/smoke_api.py` measures received packets. `deploy/scope_bootstrap.py` can also record independent Scope output batches before playback-rate clamping. Keep raw local traces under ignored `artifacts/` or `results/raw/`. [Recorded results](../results/README.md) list the scope of each measurement.
