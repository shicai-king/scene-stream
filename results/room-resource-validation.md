# 房间管理与生成资源验证记录（成员 B）

日期：2026-12-02。对象：房间目录持久化、资源状态说明、房间隔离与故障后资源复用。详细交接见 [docs/room-resource-handover.md](../docs/room-resource-handover.md)。

**验收层级分别记录：** 本次只执行 Level 1（软件与 Mock 服务）。Level 2（真实单路模型）和 Level 3（真实并发房间）未在本次环境重新执行，不能由本记录推断通过。

## 环境

| 项 | 值 |
|---|---|
| 后端 | Mock（`backend=mock`），不执行 GPU 推理 |
| 宿主机 | Linux，rootless Docker，容器使用 host 网络与 `apparmor=unconfined` |
| 服务入口 | `http://127.0.0.1:18080`，单个 Uvicorn 进程 |
| 镜像 | 由当前源码构建的 `longlive-rooms:0.1.0`，前端在镜像内用 `npm run build` 构建 |
| 持久化 | 容器内 `/app/data/rooms.json`，宿主机 `./data` volume |
| 测试 | 容器内 Python 3.12.16 + pytest 8.3.5 + pytest-asyncio 0.26.0 |

## Level 1 结果

| 检查 | 结果 | 证据 |
|---|---|---|
| 自动化测试 | PASS | `27 passed, 1 warning in 3.91s`；警告为上游 Starlette/AnyIO 弃用提示 |
| 前端类型检查与构建 | PASS | Docker web 阶段执行 `tsc --noEmit && vite build`，产出 `dist/assets/index-*.js/css` |
| 接口契约 | PASS | `scripts/export_openapi.py` 重新导出，`test_exported_openapi_matches_service` 通过 |
| 仓库审计 | PASS | `scripts/check_repository.py`：无私有/生成文件被跟踪 |
| Mock 双房间媒体 | PASS | 最终镜像上两房间各收到 85 个 JPEG，测量 5.04 / 5.07 秒；这不是模型性能 |
| 停止、回收与其他房间 | PASS | `smoke_recovery.py`：回收并重新就绪 2.21 秒，重开至 LIVE 2.18 秒，另一房间继续生成 |
| 房间目录重启恢复 | PASS | 见下节实际 API 记录 |
| 资源拒绝说明 | PASS | 容量满时返回 429，消息说明“都在使用中，可先停止一个直播间” |

`smoke_api.py` 同时检查了每房间提示词接收与重试去重，以及容量满时返回 429 且不影响现有观众。

## 房间目录持久化实测

1. 停止 `floating-garden` 释放一个槽位后，创建房间（`Idempotency-Key: member-b-verify-20261202`）：

```
201 {"id":"room-8883f63845ca","name":"持久化验证房间",...,"state":"STARTING",...,"persisted":true}
```

2. 写入的 `data/rooms.json`：

```json
{"version":1,"rooms":[{"id":"room-8883f63845ca","name":"持久化验证房间","initial_prompt":"A calm lighthouse on a rocky coast at dusk, cinematic slow pan.","color":"#a78bfa"}],"create_keys":[{"key":"member-b-verify-20261202","body":{"name":"持久化验证房间","initial_prompt":"A calm lighthouse on a rocky coast at dusk, cinematic slow pan."},"room_id":"room-8883f63845ca"}]}
```

3. 强制重建容器后启动日志：

```
manager_started workers=2 rooms=3 configured_rooms=2 restored_rooms=1 room_store=/app/data/rooms.json room_store_warning=null
```

4. 重启后房间列表：两个配置房间自动 `LIVE`（`persisted=false`），保存房间为 `STOPPED`（`persisted=true`），名称和初始提示词一致。

5. 同一幂等键重放返回 `200` 和同一房间 ID；再调用开始接口返回 `202`，房间进入 `LIVE`。

6. 容量满时启动保存房间返回：

```
429 {"error":{"code":"NO_CAPACITY","message":"现有生成资源都在使用中，可先停止一个直播间再开播"}}
```

说明：重启恢复的是房间目录入口，不是上一次的视频生成。保存房间没有自动占用槽位。

## 资源明细与故障隔离

运行中的 `/api/v1/capacity` 返回每个实例的状态、占用房间和持续时间，例如：

```json
{"free_slots":0,"available_slots":0,"reject_reason":"ALL_IN_USE","slots":[
  {"id":"mock-1","state":"BUSY","room_id":"night-walk","room_name":"雨夜漫游","reason":null,"state_s":15.9},
  {"id":"mock-2","state":"BUSY","room_id":"room-8883f63845ca","room_name":"持久化验证房间","reason":null,"state_s":1.4}
]}
```

自动化测试覆盖了 Mock 无法稳定观察的短窗口：

- 停止瞬间 `resetting_slots=1`、`reject_reason=RECLAIMING`，`slots` 中有 `RESETTING` 房间及等待秒数。
- 注入 `fail_reset` 后该实例变为 `QUARANTINED`，`reason=reset_unverified`，房间 `FAILED`；另一房间保持 `LIVE`。
- 隔离后 `reject_reason=DEGRADED`，空闲健康实例数不包含隔离实例。
- 安全停止另一房间后释放 1 个槽位，新房间复用该实例；隔离实例仍保持隔离。

## 隔离实测

停止 `floating-garden` 并重开保存房间期间，`night-walk` 的 `frame_seq` 从 290 增至 314，未受另一房间停止/启动影响。恢复后两个配置房间均回到 `LIVE`。

## 未验证与限制

- 未在本环境执行真实 Scope/LongLive 模型：没有 GPU 生成、模型加载、真实双房间并发或真实 Worker 进程替换证据。
- 未执行真实浏览器交互验证（本环境没有 Playwright/Chromium）。前端已通过 TypeScript 检查、构建并在 18080 提供新资源；页面交互需在 C 的统一环境复核。
- 回收等待只通过测试控制的短窗口和 Mock 快速回收观察；真实回收约需数十秒，C 应按实际部署重新测量。
- 房间目录无删除接口；当前 `data/rooms.json` 保留了一个 `STOPPED` 的“持久化验证房间”作为演示入口。清除方法是在服务停止时删除该文件并重启。
- 持久化写入失败只记录日志，不重试；跨进程或共享同一文件的并发写不在保证范围内。
