"""Bounded, in-memory operational measurements (not model generation FPS)."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
import time


WINDOW_S = 5.0


@dataclass
class RoomMetrics:
    relay_times: deque[float] = field(default_factory=lambda: deque(maxlen=512))
    pending_since: dict[str, float] = field(default_factory=dict)
    accepted: int = 0
    sent: int = 0
    superseded: int = 0
    expired: int = 0
    failed: int = 0
    send_latencies_ms: deque[float] = field(default_factory=lambda: deque(maxlen=256))

    def begin_generation(self):
        self.relay_times.clear()

    def frame(self, now: float | None = None):
        self.relay_times.append(time.monotonic() if now is None else now)

    def relay_fps(self, now: float) -> float:
        while self.relay_times and now - self.relay_times[0] > WINDOW_S:
            self.relay_times.popleft()
        if len(self.relay_times) < 2:
            return 0.0
        elapsed = self.relay_times[-1] - self.relay_times[0]
        return round((len(self.relay_times) - 1) / elapsed, 2) if elapsed else 0.0

    def accept(self, message_id: str, now: float | None = None):
        self.accepted += 1
        self.pending_since[message_id] = time.monotonic() if now is None else now

    def finish(self, message_id: str, status: str, now: float | None = None):
        started = self.pending_since.pop(message_id, None)
        if started is None:
            return
        if status not in {"sent", "superseded", "expired", "failed"}:
            raise ValueError("Expected a terminal prompt status")
        setattr(self, status, getattr(self, status) + 1)
        if status == "sent":
            self.send_latencies_ms.append(round(((time.monotonic() if now is None else now) - started) * 1000, 2))

    def prompt_summary(self) -> dict:
        samples = sorted(self.send_latencies_ms)
        count = len(samples)
        return {
            "accepted": self.accepted, "sent": self.sent, "superseded": self.superseded,
            "expired": self.expired, "failed": self.failed, "pending": len(self.pending_since),
            "send_latency_samples": count,
            "send_latency_mean_ms": round(sum(samples) / count, 2) if count else None,
            "send_latency_p95_ms": samples[math.ceil(count * 0.95) - 1] if count else None,
        }


@dataclass
class ViewerRenderSample:
    """Browser-reported render counts, sampled on the server's monotonic clock."""
    count: int | None = None
    at: float = 0.0
    fps: float | None = None

    def observe(self, count: object, now: float):
        if type(count) is not int or not 0 <= count <= 10**9:
            return
        if self.count is not None and now - self.at >= 0.25 and count >= self.count:
            fps = (count - self.count) / (now - self.at)
            self.fps = round(fps, 2) if fps <= 240 else None
        elif self.count is None or count < self.count:
            self.fps = None
        else:
            return
        self.count, self.at = count, now

    def current(self, now: float, ttl: float) -> float | None:
        return self.fps if now - self.at <= ttl else None
