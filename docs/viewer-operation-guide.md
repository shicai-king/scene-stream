# Viewer guide and handover notes

This guide describes the room viewer experience for handover to D. Rooms share one generation source. Joining, switching rooms, reconnecting the browser, or closing a page affects only that viewer connection.

## Entering and watching a room

1. Choose a room in the room list. The viewer joins its current shared stream and receives the room's bounded prompt history.
2. While the room is starting, the page explains that generation resources are loading and the first picture will appear automatically. Leave the page open while it prepares.
3. If a room has not started, use **开始直播**. This starts the room for everyone viewing it. If its generation service failed, wait for cleanup and use **重新启动直播**.
4. If the picture connection drops, automatic reconnection continues and **立即重连画面** becomes available. This retries only the current viewer's connection. It does not start, stop, or reset the room.
5. **弹幕 开/关** changes the overlay on this browser only. The prompt list and shared stream remain visible to other viewers.

Room startup may take longer while a model is loading. The room state and viewer connection are separate. A viewer can reconnect to an already-running room without creating a generation slot.

## Sending prompts

Enter a prompt and select **发送**. Accepted prompts appear in the room conversation and are shared with other viewers.

| Status | Meaning |
|---|---|
| 已提交 | Accepted into the room queue. It may still be waiting to send. |
| 已被更新的想法替代 | This prompt had not been sent and a newer pending prompt replaced it. |
| 已投递 | The server successfully sent the prompt to the generation service. It does not confirm a visible scene change. |
| 已过期 | The prompt expired before it could be sent. |
| 投递失败 | Sending the prompt to the generation service failed. |

The newest unsent prompt takes priority. A prompt already sent upstream cannot be reliably cancelled. Scene changes may appear gradually as generation progresses.

## Switching rooms and leaving

Selecting another room closes this browser's current viewer connection and joins the selected room. It does not stop or reset the previous room. Closing the page also leaves only the viewer connection. Other viewers continue seeing the same room stream and prompts.

Use **停止直播** only when the intention is to stop generation for everyone in the room. It is a room-level operation, while **立即重连画面** is viewer-level.

## Generation resources and restarts

The sidebar shows how many generation slots are active and has a **生成资源明细** list:

- **生成中** — the slot is serving a live room.
- **准备中** — a room is starting and holds the slot.
- **回收中** — a stopped or failed room is closing the upstream connection and verifying cleanup. The list shows how long the slot has been waiting. It is not free until verification succeeds.
- **可用** — a slot can start another room immediately.
- **已隔离** — cleanup did not pass verification (or the startup health check failed). The slot is not reused automatically, so other rooms cannot affect it. An operator should check the deployment log.

If no slot is free, the same text explains whether the limit was reached, resources are still being reclaimed, or some are quarantined. You can keep watching existing rooms; starting a new room needs a free slot.

Rooms created through the page are marked **已保存**. Their name and initial prompt are kept across a service restart, and they reappear in the list as **未开播**. Starting one creates a fresh generation session. The saved entry does not restore the previous picture, prompt history or viewers.

## Troubleshooting

- If the page says **正在准备直播画面**, keep the room selected and wait for startup to complete.
- If the stream status says it is reconnecting, wait for automatic recovery or select **立即重连画面**.
- If the room says **连接异常**, use **重新启动直播** after the room has finished cleanup. A room whose slot was quarantined cannot be restarted until the operator resolves the deployment issue; other rooms stay usable.
- If **生成资源明细** says a slot is **回收中**, wait for cleanup and verification. The slot is not available while it is being reclaimed.
- If a saved room reappears as **未开播** after a restart, start it explicitly. Room-directory restoration does not restore the previous generation session.
- If prompt delivery fails, retry the prompt from the same room. An accepted status means the room accepted it, while a sent status only means upstream delivery succeeded.
- If new prompts replace one another before delivery, submit the latest desired prompt again after the queue settles.

## Operator notes

- The app API is same-origin. For local development, follow `README.md` and use the Mock backend.
- Check the room state before asking a viewer to retry. Viewer reconnect does not repair a failed generation worker.
- Keep Level 1 software checks, Level 2 real single-stream checks, and Level 3 real concurrent-room checks as separate reports. A Mock stream validates room interaction and transport, not real model performance.
