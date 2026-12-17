from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CreateRoom(StrictModel):
    name: str = Field(min_length=1, max_length=60)
    initial_prompt: str = Field(min_length=1, max_length=1500)


class PromptRequest(StrictModel):
    client_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    message_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    nickname: str = Field(default="观众", min_length=1, max_length=24)
    text: str = Field(min_length=1, max_length=1500)


class PromptView(BaseModel):
    id: str
    seq: int
    nickname: str
    text: str
    status: Literal["accepted", "superseded", "sent", "expired", "failed"]
    accepted_at: str
    sent_at: str | None = None


class RoomView(BaseModel):
    id: str
    name: str
    color: str
    initial_prompt: str
    current_prompt: str
    state: str
    backend: str | None
    viewers: int
    frame_seq: int
    source_frames: int
    source_fps: float
    first_frame_ms: float | None
    error: str | None
    prompt_seq: int
    persisted: bool = False


class RoomList(BaseModel):
    items: list[RoomView]
    next_cursor: str | None


class WorkerSlot(BaseModel):
    id: str
    state: str
    room_id: str | None = None
    room_name: str | None = None
    # Machine-readable reason for a QUARANTINED slot (for example
    # reset_unverified or startup_probe_failed). Never a worker address.
    reason: str | None = None
    state_s: float | None = None


class Capacity(BaseModel):
    total_slots: int
    active_sessions: int
    reserved_sessions: int
    resetting_slots: int
    quarantined_slots: int
    free_slots: int
    available_slots: int
    effective_limit: int
    # Explains why no new room can start. None when available_slots > 0.
    reject_reason: str | None = None
    slots: list[WorkerSlot] = Field(default_factory=list)
    policy: str = "reject"


class PromptMetrics(BaseModel):
    accepted: int
    sent: int
    superseded: int
    expired: int
    failed: int
    pending: int
    send_latency_samples: int
    send_latency_mean_ms: float | None
    send_latency_p95_ms: float | None


class RoomPerformance(BaseModel):
    room_id: str
    name: str
    backend: str | None
    state: str
    viewers: int
    source_fps: float | None
    relay_fps: float | None
    viewer_render_fps_mean: float | None
    viewer_render_samples: int
    relay_frames: int
    first_frame_ms: float | None
    prompts: PromptMetrics


class PerformanceSnapshot(BaseModel):
    sampled_at_utc: str
    uptime_s: float
    active_rooms: int
    total_viewers: int
    capacity: Capacity
    rooms: list[RoomPerformance]


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        self.message = message
