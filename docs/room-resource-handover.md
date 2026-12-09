# 房间与生成资源管理：交接说明（成员 B → 成员 C）

本文说明成员 B 负责的房间管理与资源管理改动，供 C 统一集成、验收和编写运行说明使用。功能范围严格限定为：房间目录持久化、资源状态说明、房间隔离与故障后资源复用。不改变视频生成模型、Scope 版本或现有接口语义。

## 1. 改动摘要

| 改动 | 行为 |
|---|---|
| 房间目录持久化 | 网页创建的房间保存名称、初始提示词和颜色；服务重启后房间重新出现在列表中，状态为 `STOPPED`，可再次开播 |
| 创建幂等持久化 | 创建房间的 `Idempotency-Key` 与房间 ID 一并保存；服务重启后同一请求仍返回 200 和原房间 |
| 资源明细接口 | `/api/v1/capacity` 新增 `free_slots`、`reject_reason` 和 `slots`；每个生成实例返回状态、占用房间、隔离原因和当前状态持续时间 |
| 资源说明文案 | 网页侧栏显示生成中、准备中、回收等待、隔离和可用状态；开播或新建被拒绝时说明具体原因 |
| 故障隔离验证 | 清理未通过验证的实例进入 `QUARANTINED` 并记录原因，其他房间继续运行；正常回收的实例可被新房间复用 |

## 2. 配置与运行

本地 Mock（仓库通用方式，默认端口 8080）：

```bash
docker compose up --build -d
```

容器内默认使用 `/app/data/rooms.json`，宿主机目录 `./data` 通过 volume 挂载。内容只包含房间条目和创建幂等记录，可能含用户输入的提示词，已加入 `.gitignore`，不要提交。

仓库只提交通用配置：`compose.yaml` 默认使用 8080，`Dockerfile` 使用官方基础镜像。`compose.local.yaml`、`Dockerfile.local`、`run.txt` 是某些部署机器（rootless Docker、18080 端口）的本地覆盖，已被 `.gitignore` 忽略，其他协作者不需要也不要提交它们。

相关环境变量：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `ROOM_STORE_PATH` | `data/rooms.json`（容器内 `/app/data/rooms.json`） | 房间目录文件；显式设为空值可关闭持久化 |
| `MOCK_WORKER_COUNT` | `2` | 生成实例数量，即并发生成容量 |

共享盘或真实模型部署沿用原有 Compose 生成方式。当前 `scripts/render_scope_deployment.py` 已为 hub 生成 `./data:/app/data` 挂载和 `ROOM_STORE_PATH=/app/data/rooms.json`。如果现场使用的是改动前生成的 `compose.scope.local.yaml`，需要重新生成或手动补上这两项；否则容器重建后网页创建的房间不会保留。

## 3. 接口变化

`GET /api/v1/capacity` 新增字段（旧字段保留）：

```json
{
  "free_slots": 1,
  "reject_reason": null,
  "slots": [
    {"id": "mock-1", "state": "BUSY", "room_id": "night-walk", "room_name": "雨夜漫游",
     "reason": null, "state_s": 12.4},
    {"id": "mock-2", "state": "RESETTING", "room_id": "room-abc", "room_name": "新房间",
     "reason": null, "state_s": 4.1}
  ]
}
```

`reject_reason` 仅在 `available_slots == 0` 时出现：

| 值 | 含义 |
|---|---|
| `ALL_IN_USE` | 所有可用实例都在生成或准备中 |
| `RECLAIMING` | 没有空闲实例，且有实例正在回收并等待验证 |
| `DEGRADED` | 没有空闲实例，且部分实例因故障被隔离 |
| `ALL_QUARANTINED` | 全部实例都被隔离 |
| `GENERATION_LIMIT` | 有物理空闲实例，但已达到配置的并发生成上限 |
| `SHUTTING_DOWN` / `NO_WORKERS` | 服务关闭中 / 未配置生成实例 |

`GET /api/v1/rooms` 和单房间接口的 `RoomView` 新增 `persisted`。它只表示房间条目来自/已写入持久化目录，**不表示**生成状态、观众或弹幕历史被恢复。

`slots[].reason` 目前为：

- `reset_unverified`：停止后的清理未通过验证，实例被隔离；
- `startup_probe_failed`：启动时 Scope 健康检查失败，实例被隔离。

`slots[].id` 是配置中的实例标识，不包含后端地址或私有 Scope session ID。

## 4. 重启语义

- 配置文件中预置的房间仍按 `AUTO_START` 自动开播。
- 网页创建并保存的房间重启后恢复为 `STOPPED`，不会自动占用生成槽位，需要用户显式“开始直播”。
- 重启不会恢复上一次的视频画面、已发送提示词、观众连接或弹幕历史。恢复房间目录不等于恢复生成状态。
- 创建幂等映射写盘失败时，房间仍会正常创建和生成；日志记录 `room_store_save_failed`。此时重启后的重放可能创建新房间，这是已知限制。
- 损坏或无法读取的房间目录会记录 `room_store_unavailable` 并以空目录启动，不阻塞服务。

## 5. 已知限制

1. 当前没有删除房间接口。要清除某个已保存房间，需要在服务停止时编辑或删除 `ROOM_STORE_PATH` 指向的文件，再启动服务。
2. 持久化是单进程、尽力而为的原子写（临时文件 + `os.replace`）。不提供跨进程锁或多实例共享同一文件的保证。
3. 房间目录只保存名称、初始提示词、颜色和创建幂等记录。`current_prompt`、弹幕历史、观众数和生成帧均不保存。
4. 隔离实例不会自动恢复，需要人工检查部署日志并重启对应 Worker；其他房间和剩余槽位不受影响。
5. 本次验证的 Level 1 使用 Mock 后端。真实 GPU 的资源回收、故障隔离和双房间隔离需要在 C 的统一 GPU 环境中重新执行；不得把 Mock 帧率当作真实模型性能。
6. 若真实部署使用生成的 Compose 文件，需确认持久化 volume 和 `ROOM_STORE_PATH` 已加入；旧部署文件不会自动获得该配置。

## 6. 建议 C 执行的验收项

```bash
# 软件检查（在仓库根目录，Python 3.12 环境）
uv run pytest -q
npm ci && npm run build

# Mock 服务启动后
uv run python scripts/smoke_api.py --rooms 2 --seconds 30
uv run python scripts/smoke_recovery.py --room night-walk --other-room floating-garden
```

手工检查：

1. 停止一个房间，确认另一个房间继续接收画面。
2. 新建一个房间，确认列表出现“已保存”标记，`/api/v1/capacity` 的 `slots` 显示其占用实例。
3. 重启服务，确认新房间仍在列表中且为“未开播”，可再次开播。
4. 在容量已满时尝试开播或新建，确认页面和接口都说明具体原因（占用、回收或隔离）。
5. 真实 GPU 环境中检查正常回收后槽位复用、注入清理失败后实例隔离且其他房间不中断。

验证记录见 [results/room-resource-validation.md](../results/room-resource-validation.md)。
