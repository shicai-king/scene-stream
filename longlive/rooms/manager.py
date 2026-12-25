from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass, field
import json
import struct
import time
import uuid
import httpx

from .admission import PoolSample, RoomAdmission
from .config import RoomConfig, Settings, WorkerConfig
from .eventlog import EventLog, utc_now
from .media import ReadyProcess, ScopeSource, make_source
from .metrics import RoomMetrics, ViewerRenderSample
from .schemas import ApiError, Capacity, CreateRoom, PromptRequest, PromptView, RoomView, WorkerSlot, PerformanceSnapshot, RoomPerformance
from .store import MAX_CREATE_KEYS, RoomStore


@dataclass
class Worker:
    config: WorkerConfig
    state: str = "FREE"
    room_id: str | None = None
    reason: str | None = None
    since: float = field(default_factory=time.monotonic)
    ready_process: ReadyProcess | None = field(default=None, repr=False)


@dataclass
class Viewer:
    id: str
    events: deque = field(default_factory=deque)
    notify: asyncio.Event = field(default_factory=asyncio.Event)
    frame: bytes | None = None
    last_seen: float = field(default_factory=time.monotonic)
    overflow: bool = False
    render_sample: ViewerRenderSample = field(default_factory=ViewerRenderSample)


@dataclass
class Room:
    config: RoomConfig
    state: str = "STOPPED"
    worker: Worker | None = None
    source: object | None = None
    start_task: asyncio.Task | None = None
    close_task: asyncio.Task | None = None
    prompt_task: asyncio.Task | None = None
    prompt_notify: asyncio.Event = field(default_factory=asyncio.Event)
    pending: PromptView | None = None
    pending_deadline: float = 0
    sequence: int = 0
    event_sequence: int = 0
    history: deque = field(default_factory=deque)
    dedupe: OrderedDict = field(default_factory=OrderedDict)
    viewers: dict[str, Viewer] = field(default_factory=dict)
    current_prompt: str = ""
    frame_seq: int = 0
    source_frames: int = 0
    source_fps: float = 0
    first_frame_ms: float | None = None
    started: float = 0
    last_frame: bytes | None = None
    last_frame_time: float = 0
    error: str | None = None
    backend: str | None = None
    persisted: bool = False
    metrics: RoomMetrics = field(default_factory=RoomMetrics)


class RoomManager:
    upstream_transport = "webrtc"

    def __init__(self, settings: Settings, source_factory=make_source, *, admission: RoomAdmission | None = None):
        self.settings = settings
        self.metrics_started = time.monotonic()
        self.admission = admission
        self.log = EventLog(settings.log_path)
        self.workers = [Worker(w) for w in settings.workers]
        self.configured_room_ids = [r.id for r in settings.rooms]
        self.rooms = {r.id: Room(r, current_prompt=r.initial_prompt) for r in settings.rooms}
        self.lock = asyncio.Lock()
        self.store = RoomStore(settings.room_store_path, self.log)
        self._store_task: asyncio.Task | None = None
        self._store_dirty = False
        self.restored_rooms = 0
        stored_rooms, stored_keys = self.store.load()
        for room in stored_rooms:
            if room.id in self.rooms:
                continue
            if len(self.rooms) >= settings.max_rooms:
                self.log.emit("room_restore_skipped", room_id=room.id, reason="room_limit")
                break
            self.rooms[room.id] = Room(room, current_prompt=room.initial_prompt, persisted=True)
            self.restored_rooms += 1
        self.create_keys: OrderedDict = OrderedDict()
        for key, value in stored_keys.items():
            if value[1] in self.rooms and self.rooms[value[1]].persisted:
                self.create_keys[key] = value
        self.source_factory = source_factory
        self.shutting_down = False
        self.monitor: asyncio.Task | None = None

    def _set_worker(self, worker: Worker, state: str, reason: str | None = None):
        if worker.state != state:
            worker.since = time.monotonic()
        worker.state, worker.reason = state, reason

    async def startup(self):
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            for worker in self.workers:
                if worker.config.backend == "scope":
                    try:
                        (await client.get(worker.config.endpoint.rstrip("/") + "/health")).raise_for_status()
                        if worker.config.control_endpoint:
                            (await client.get(worker.config.control_endpoint.rstrip("/") + "/healthz")).raise_for_status()
                    except httpx.HTTPError as exc:
                        self._set_worker(worker, "QUARANTINED", "startup_probe_failed")
                        self.log.emit("worker_startup_probe_failed", worker_id=worker.config.id, error=str(exc))
        self.monitor = asyncio.create_task(self._monitor())
        # auto_start applies to configured rooms only. Restored rooms keep their
        # directory entry but return as STOPPED so a restart does not silently
        # consume generation slots or imply that old generation state survived.
        if self.settings.auto_start:
            for room_id in self.configured_room_ids:
                try:
                    await self.start(room_id)
                except ApiError as exc:
                    self.rooms[room_id].error = exc.message
        self.log.emit("manager_started", workers=len(self.workers), rooms=len(self.rooms),
                      configured_rooms=len(self.configured_room_ids), restored_rooms=self.restored_rooms,
                      room_store=str(self.store.path) if self.store.enabled else None,
                      room_store_warning=self.store.warning)

    def _schedule_save(self) -> asyncio.Task | None:
        """Schedule at most one writer. The caller holds the allocation lock."""
        if not self.store.enabled:
            return None
        self._store_dirty = True
        if self._store_task is None or self._store_task.done():
            self._store_task = asyncio.create_task(self._save_directory())
        return self._store_task

    async def _save_directory(self):
        # Only immutable room entries and a snapshot of create keys cross the
        # thread boundary. All allocations and viewer operations stay live
        # while the filesystem flushes. New creates coalesce into the next save.
        while True:
            async with self.lock:
                if not self._store_dirty:
                    return
                self._store_dirty = False
                entries = [r.config for r in self.rooms.values()
                           if r.config.id not in self.configured_room_ids]
                keys = self.create_keys.copy()
            saved = await asyncio.to_thread(self.store.save, entries, keys)
            if saved:
                async with self.lock:
                    for entry in entries:
                        self.rooms[entry.id].persisted = True
            else:
                self.log.emit("room_store_save_failed", path=str(self.store.path), rooms=len(entries))

    def room(self, room_id: str) -> Room:
        if room_id not in self.rooms:
            raise ApiError(404, "ROOM_NOT_FOUND", "直播间不存在")
        return self.rooms[room_id]

    def view(self, room: Room) -> RoomView:
        return RoomView(id=room.config.id, name=room.config.name, color=room.config.color,
                        initial_prompt=room.config.initial_prompt, current_prompt=room.current_prompt,
                        state=room.state, backend=room.backend, viewers=len(room.viewers),
                        frame_seq=room.frame_seq, source_frames=room.source_frames,
                        source_fps=room.source_fps, first_frame_ms=room.first_frame_ms,
                        error=room.error, prompt_seq=room.sequence, persisted=room.persisted)

    def _reject_reason(self, available: int, states: list[str], pool_limited: bool) -> str | None:
        free, resetting, quarantined = states.count("FREE"), states.count("RESETTING"), states.count("QUARANTINED")
        busy = states.count("BUSY") + states.count("RESERVED")
        if self.shutting_down:
            return "SHUTTING_DOWN"
        if available > 0:
            return None
        if not states:
            return "NO_WORKERS"
        if free > 0 and pool_limited:
            return "POOL_LIMIT"
        if free > 0:
            return "GENERATION_LIMIT"
        if quarantined == len(states):
            return "ALL_QUARANTINED"
        if resetting:
            return "RECLAIMING"
        if quarantined:
            return "DEGRADED"
        if busy:
            return "ALL_IN_USE"
        return "NO_CAPACITY"

    async def observe_pool(self, sample: PoolSample):
        """Use only observations from the pool owner, never viewer requests."""
        if self.admission is None:
            raise RuntimeError("Dynamic admission is disabled")
        async with self.lock:
            self.admission.observe(sample)

    def capacity(self) -> Capacity:
        states = [w.state for w in self.workers]
        active, reserved = states.count("BUSY"), states.count("RESERVED")
        resetting, quarantined, free = states.count("RESETTING"), states.count("QUARANTINED"), states.count("FREE")
        healthy = sum(s in {"FREE", "RESERVED", "BUSY"} for s in states)
        limit = min(healthy, self.settings.active_limit or healthy)
        pool_limited = False
        now = time.monotonic()
        if self.admission is not None:
            # Count a reservation immediately. Even after stopping, a worker
            # may own memory until its cleanup has been verified.
            ceiling = self.admission.limit(now=now, running=active) - resetting - quarantined
            pool_limited = ceiling < limit and active + reserved < limit
            limit = max(active + reserved, min(limit, ceiling))
        available = 0 if self.shutting_down else max(0, min(free, limit - active - reserved))
        slots = [WorkerSlot(id=w.config.id, state=w.state, room_id=w.room_id,
                            room_name=self.rooms[w.room_id].config.name if w.room_id in self.rooms else None,
                            reason=w.reason, state_s=round(now - w.since, 1))
                 for w in self.workers]
        return Capacity(total_slots=healthy, active_sessions=active, reserved_sessions=reserved,
                        resetting_slots=resetting, quarantined_slots=quarantined, free_slots=free,
                        available_slots=available, effective_limit=limit,
                        reject_reason=self._reject_reason(available, states, pool_limited), slots=slots)

    def performance(self) -> PerformanceSnapshot:
        now = time.monotonic()
        rows = []
        for room in self.rooms.values():
            live = room.state == "LIVE"
            rates = [rate for viewer in room.viewers.values()
                     if (rate := viewer.render_sample.current(now, self.settings.lease_ttl_s)) is not None]
            rows.append(RoomPerformance(
                room_id=room.config.id, name=room.config.name, backend=room.backend, state=room.state,
                viewers=len(room.viewers), source_fps=room.source_fps if live else None,
                relay_fps=room.metrics.relay_fps(now) if live else None,
                viewer_render_fps_mean=round(sum(rates) / len(rates), 2) if live and rates else None,
                viewer_render_samples=len(rates) if live else 0,
                relay_frames=room.frame_seq, first_frame_ms=room.first_frame_ms,
                prompts=room.metrics.prompt_summary()))
        return PerformanceSnapshot(sampled_at_utc=utc_now(), uptime_s=round(now-self.metrics_started, 2),
                                   active_rooms=sum(r.state == "LIVE" for r in self.rooms.values()),
                                   total_viewers=sum(len(r.viewers) for r in self.rooms.values()),
                                   capacity=self.capacity(), rooms=rows)

    def _allocation_message(self, reason: str | None) -> str:
        return {
            "SHUTTING_DOWN": "服务正在关闭，暂时不能开播",
            "NO_WORKERS": "没有配置生成实例，暂时不能开播",
            "POOL_LIMIT": "显存余量不足或读数尚未确认，暂不新开房，已有直播仍可观看",
            "GENERATION_LIMIT": "已达到配置的并发生成上限，现有直播间仍可加入",
            "ALL_QUARANTINED": "全部生成资源已被隔离，请检查启动和清理记录",
            "RECLAIMING": "生成资源正在回收，验证完成后自动释放，请稍后再试",
            "DEGRADED": "部分生成资源因故障被隔离，当前没有空闲资源，可先停止一个直播间",
            "ALL_IN_USE": "现有生成资源都在使用中，可先停止一个直播间再开播",
        }.get(reason, "生成资源已满，现有直播间仍可加入")

    def _allocate(self, room: Room):
        capacity = self.capacity()
        if self.shutting_down or capacity.available_slots <= 0:
            raise ApiError(429, "NO_CAPACITY", self._allocation_message(capacity.reject_reason))
        worker = next(w for w in self.workers if w.state == "FREE")
        self._set_worker(worker, "RESERVED")
        worker.room_id = room.config.id
        room.worker, room.state, room.backend = worker, "STARTING", worker.config.backend
        room.error, room.first_frame_ms = None, None
        room.frame_seq, room.source_frames, room.source_fps = 0, 0, 0
        room.metrics.begin_generation()
        for viewer in room.viewers.values():
            viewer.render_sample = ViewerRenderSample()
        room.last_frame, room.started = None, time.monotonic()
        room.current_prompt = room.config.initial_prompt
        room.start_task = asyncio.create_task(self._run(room, worker))
        self._event(room, "room_state", {"room": self.view(room).model_dump()})

    async def start(self, room_id: str):
        async with self.lock:
            room = self.room(room_id)
            if room.state in {"LIVE", "STARTING"}:
                return self.view(room)
            if room.state == "CLOSING":
                raise ApiError(409, "ROOM_CLOSING", "直播间正在回收资源")
            self._allocate(room)
            return self.view(room)

    async def create(self, request: CreateRoom, key: str):
        async with self.lock:
            body = request.model_dump()
            if key in self.create_keys:
                previous, room_id = self.create_keys[key]
                if previous != body:
                    raise ApiError(409, "IDEMPOTENCY_CONFLICT", "同一幂等键不能对应不同内容")
                return self.view(self.room(room_id)), False
            if len(self.rooms) >= self.settings.max_rooms:
                raise ApiError(429, "ROOM_LIMIT", "房间目录已达配置上限")
            room_id = "room-" + uuid.uuid4().hex[:12]
            room = Room(RoomConfig(id=room_id, name=request.name, initial_prompt=request.initial_prompt),
                        current_prompt=request.initial_prompt)
            self._allocate(room)
            self.rooms[room_id] = room
            self.create_keys[key] = (body, room_id)
            if len(self.create_keys) > MAX_CREATE_KEYS:
                self.create_keys.popitem(last=False)
            worker_id = room.worker.config.id
            writer = self._schedule_save()
        if writer is not None:
            # A disconnected creator must not cancel another room's write.
            await asyncio.shield(writer)
        self.log.emit("room_created", room_id=room_id, worker_id=worker_id, persisted=room.persisted)
        return self.view(room), True

    async def _run(self, room: Room, worker: Worker):
        if room.state != "STARTING" or room.worker is not worker:
            return
        try:
            source = self.source_factory(worker.config, self.settings, room.config.initial_prompt)
        except Exception as exc:
            # Construction failed without a cleanup handle. Do not silently
            # return an unverified instance to the pool.
            async with self.lock:
                if room.state == "STARTING" and room.worker is worker:
                    self._set_worker(worker, "QUARANTINED", "source_init_failed")
                    worker.room_id = None
                    room.worker, room.state = None, "FAILED"
                    room.error = "生成服务初始化失败，已隔离对应实例。"
                    self._event(room, "room_state", {"room": self.view(room).model_dump()})
                    self.log.emit("source_init_failed", room_id=room.config.id, error=type(exc).__name__)
            return
        if isinstance(source, ScopeSource):
            source.ready_process, worker.ready_process = worker.ready_process, None
        room.source = source

        async def on_frame(jpeg, meta):
            if room.source is not source or room.state not in {"STARTING", "LIVE"}:
                return
            room.frame_seq += 1
            room.metrics.frame()
            room.last_frame_time = time.monotonic()
            room.source_frames, room.source_fps = meta["source_frames"], meta["source_fps"]
            if room.first_frame_ms is None:
                room.first_frame_ms = round((time.monotonic() - room.started) * 1000, 2)
                self.log.emit("first_upstream_frame", room_id=room.config.id, worker_id=worker.config.id, elapsed_ms=room.first_frame_ms)
            header = json.dumps({"room_id": room.config.id, "frame_seq": room.frame_seq, "created_at": utc_now(), **meta}, separators=(",", ":")).encode()
            room.last_frame = struct.pack("!I", len(header)) + header + jpeg
            for viewer in room.viewers.values():
                viewer.frame = room.last_frame
                viewer.notify.set()

        async def on_error(message):
            if room.source is source and room.state in {"STARTING", "LIVE"}:
                room.error = "视频流意外中断，正在回收生成资源。"
                self.log.emit("upstream_failure", room_id=room.config.id, worker_id=worker.config.id, error=message)
                # Do not await shutdown from a task that shutdown itself must cancel.
                asyncio.create_task(self.stop(room.config.id, failed=True, expected_source=source))

        try:
            await source.start(on_frame, on_error)
            async with self.lock:
                if room.state != "STARTING" or room.source is not source:
                    return
                room.state = "LIVE"
                self._set_worker(worker, "BUSY")
                room.prompt_task = asyncio.create_task(self._deliver(room))
                self._event(room, "room_state", {"room": self.view(room).model_dump()})
                self.log.emit("room_live", room_id=room.config.id, worker_id=worker.config.id, backend=worker.config.backend)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if room.state != "STARTING" or room.source is not source:
                return
            room.error = "生成服务启动失败，请检查部署日志。"
            self.log.emit("room_start_failed", room_id=room.config.id, error=f"{type(exc).__name__}: {exc}")
            asyncio.create_task(self.stop(room.config.id, failed=True, expected_source=source))

    def _event(self, room: Room, kind: str, data: dict):
        room.event_sequence += 1
        event = {"type": kind, "event_seq": room.event_sequence, "room_id": room.config.id, **data}
        for viewer in room.viewers.values():
            if len(viewer.events) >= 128:
                viewer.overflow = True
            else:
                viewer.events.append(event)
            viewer.notify.set()

    async def accept_prompt(self, room_id: str, request: PromptRequest):
        async with self.lock:
            room = self.room(room_id)
            key = (request.client_id, request.message_id)
            body = request.model_dump()
            if key in room.dedupe:
                previous, message = room.dedupe[key]
                if previous != body:
                    raise ApiError(409, "IDEMPOTENCY_CONFLICT", "消息 ID 已用于不同内容")
                return message
            if room.state != "LIVE":
                raise ApiError(409, "ROOM_NOT_LIVE", "直播间尚未开始生成，请稍候")
            if room.pending:
                room.pending.status = "superseded"
                room.metrics.finish(room.pending.id, "superseded")
                self._event(room, "prompt_status", {"prompt": room.pending.model_dump()})
                self.log.emit("prompt_superseded", room_id=room_id, seq=room.pending.seq)
            room.sequence += 1
            message = PromptView(id=uuid.uuid4().hex, seq=room.sequence, nickname=request.nickname, text=request.text, status="accepted", accepted_at=utc_now())
            room.metrics.accept(message.id)
            room.history.append(message)
            while len(room.history) > self.settings.history_limit:
                room.history.popleft()
            room.dedupe[key] = (body, message)
            if len(room.dedupe) > 2048:
                room.dedupe.popitem(last=False)
            room.pending, room.pending_deadline = message, time.monotonic() + self.settings.prompt_ttl_s
            room.prompt_notify.set()
            self._event(room, "prompt", {"prompt": message.model_dump()})
            self.log.emit("prompt_accepted", room_id=room_id, seq=message.seq, message_id=message.id)
            return message

    async def _deliver(self, room: Room):
        try:
            while room.state == "LIVE":
                await room.prompt_notify.wait()
                await asyncio.sleep(self.settings.prompt_interval_s)
                async with self.lock:
                    if room.state != "LIVE":
                        return
                    message, deadline = room.pending, room.pending_deadline
                    room.pending = None
                    room.prompt_notify.clear()
                if message is None:
                    continue
                if time.monotonic() > deadline:
                    message.status = "expired"
                else:
                    try:
                        await room.source.send_prompt(message.text)
                        message.status, message.sent_at = "sent", utc_now()
                        room.current_prompt = message.text
                    except asyncio.CancelledError:
                        message.status = "failed"
                        room.metrics.finish(message.id, "failed")
                        self._event(room, "prompt_status", {"prompt": message.model_dump()})
                        raise
                    except Exception as exc:
                        message.status = "failed"
                        self.log.emit("prompt_delivery_failed", room_id=room.config.id, seq=message.seq, error=str(exc))
                room.metrics.finish(message.id, message.status)
                self._event(room, "prompt_status", {"prompt": message.model_dump()})
                self.log.emit("prompt_" + message.status, room_id=room.config.id, seq=message.seq)
        except asyncio.CancelledError:
            raise

    async def join(self, room_id: str):
        async with self.lock:
            room = self.room(room_id)
            if len(room.viewers) >= self.settings.max_viewers_per_room:
                raise ApiError(429, "VIEWER_LIMIT", "直播间观看人数已达配置上限")
            viewer = Viewer(uuid.uuid4().hex)
            room.viewers[viewer.id] = viewer
            viewer.frame = room.last_frame
            viewer.events.append({"type": "snapshot", "room": self.view(room).model_dump(), "history": [m.model_dump() for m in room.history], "viewer_id": viewer.id, "heartbeat_interval_s": self.settings.heartbeat_interval_s, "event_seq": room.event_sequence})
            self._event(room, "viewers", {"count": len(room.viewers)})
            self.log.emit("viewer_joined", room_id=room_id, viewer_id=viewer.id)
            return room, viewer

    async def leave(self, room: Room, viewer: Viewer):
        async with self.lock:
            room.viewers.pop(viewer.id, None)
            self._event(room, "viewers", {"count": len(room.viewers)})
            self.log.emit("viewer_left", room_id=room.config.id, viewer_id=viewer.id)

    async def stop(self, room_id: str, failed=False, *, expected_source=None):
        async with self.lock:
            room = self.room(room_id)
            # A queued failure may reach the lock after a different source
            # has already taken over the same room.
            if expected_source is not None and room.source is not expected_source:
                return self.view(room)
            if room.state in {"STOPPED", "FAILED", "CLOSING"}:
                return self.view(room)
            room.state = "CLOSING"
            room.last_frame = None
            for viewer in room.viewers.values():
                viewer.frame = None
            if room.worker:
                self._set_worker(room.worker, "RESETTING")
            room.close_task = asyncio.create_task(self._cleanup(room, failed))
            self._event(room, "room_state", {"room": self.view(room).model_dump()})
            return self.view(room)

    async def _cleanup(self, room: Room, failed: bool):
        worker, source = room.worker, room.source
        for task in (room.start_task, room.prompt_task):
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if room.pending:
            room.pending.status = "failed"
            room.metrics.finish(room.pending.id, "failed")
            self._event(room, "prompt_status", {"prompt": room.pending.model_dump()})
            room.pending = None
        safe = False
        try:
            # If start was cancelled before it created a source, nothing used the worker.
            safe = True if source is None else await source.stop()
        except Exception as exc:
            room.error = "资源恢复失败，已隔离对应生成实例。"
            self.log.emit("worker_recovery_failed", room_id=room.config.id, error=f"{type(exc).__name__}: {exc}")
        async with self.lock:
            if worker:
                worker.ready_process = (source.ready_process
                                        if safe and isinstance(source, ScopeSource) else None)
                self._set_worker(worker, "FREE" if safe else "QUARANTINED",
                                 None if safe else "reset_unverified")
                worker.room_id = None
            room.worker, room.source, room.last_frame = None, None, None
            room.state = "FAILED" if failed or not safe else "STOPPED"
            if not safe and not room.error:
                room.error = "生成资源清理未通过验证，已隔离对应实例。其他直播间仍可运行。"
            self._event(room, "room_state", {"room": self.view(room).model_dump()})
            self.log.emit("room_closed", room_id=room.config.id, state=room.state,
                          worker_state=worker.state if worker else None,
                          worker_reason=worker.reason if worker else None)

    async def _monitor(self):
        while True:
            await asyncio.sleep(5)
            for room in list(self.rooms.values()):
                if room.state == "LIVE":
                    self.log.emit("stream_stats", room_id=room.config.id, source_frames=room.source_frames, source_fps=room.source_fps, relay_frames=room.frame_seq, viewers=len(room.viewers))
                    if time.monotonic() - room.last_frame_time > self.settings.media_stall_timeout_s:
                        room.error = "上游画面停止产生新帧，正在回收生成资源。"
                        await self.stop(room.config.id, failed=True, expected_source=room.source)

    async def shutdown(self):
        self.shutting_down = True
        if self.monitor:
            self.monitor.cancel()
            await asyncio.gather(self.monitor, return_exceptions=True)
        for room_id in list(self.rooms):
            await self.stop(room_id)
        tasks = [r.close_task for r in self.rooms.values() if r.close_task]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._store_task is not None:
            await asyncio.shield(self._store_task)
        self.log.close()
