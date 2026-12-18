"""Opt-in admission for one calibrated, homogeneous generation pool.

GPU telemetry belongs to the owner of the model. The hub never needs GPU
access, shell commands, or a public endpoint accepting capacity reports.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import time


def _valid_time(value: float) -> bool:
    return type(value) in (float, int) and 0 <= value < math.inf


@dataclass(frozen=True)
class PoolSample:
    """One monotonic observation on the hub's clock, in binary MiB.

    Only memory already charged to this pool may be added back to free_mib.
    A budget is an upper bound on the whole pool, including those allocations.
    """

    pool: str
    observed_at: float
    total_mib: int
    free_mib: int
    owned_mib: int
    healthy: bool
    budget_mib: int | None = None

    def usable_mib(self) -> int:
        values = self.total_mib, self.free_mib, self.owned_mib
        if any(type(v) is not int or v < 0 for v in values):
            return 0
        accounted = self.free_mib + self.owned_mib
        if self.healthy is not True or accounted > self.total_mib:
            return 0
        if self.budget_mib is None:
            return accounted
        if type(self.budget_mib) is not int or self.budget_mib < 0:
            return 0
        return min(accounted, self.budget_mib)


class RoomAdmission:
    """Use measured pool peaks for 1..N rooms, never interpolate between cards.

    Include only counts whose performance was tested on this pool. A pool
    identifier must bind one device, generation mode, size and frame target.
    A single low reading closes admission immediately. Expansion waits for
    several consecutive healthy readings. Existing sessions always continue.
    """

    def __init__(
        self,
        pool: str,
        peaks_mib: tuple[int, ...],
        *,
        reserve_mib: int = 1024,
        max_age_s: float = 3.0,
        recovery_samples: int = 3,
    ):
        if not isinstance(pool, str) or not pool.strip():
            raise ValueError("A pool identity is required")
        if not peaks_mib or any(type(p) is not int or p <= 0 for p in peaks_mib):
            raise ValueError("Provide a positive measured peak for each room count")
        if type(reserve_mib) is not int or reserve_mib < 0:
            raise ValueError("Invalid memory reserve")
        if not _valid_time(max_age_s) or max_age_s == 0:
            raise ValueError("Invalid telemetry lifetime")
        if type(recovery_samples) is not int or not 1 <= recovery_samples <= 100:
            raise ValueError("Invalid recovery window")
        self.pool = pool
        self.peaks_mib = tuple(peaks_mib)
        self.reserve_mib = reserve_mib
        self.max_age_s = max_age_s
        self._limits: deque[int] = deque(maxlen=recovery_samples)
        self._last: float | None = None

    def observe(self, sample: PoolSample, *, now: float | None = None) -> None:
        """Call in the manager's event loop. Never block allocation on a probe."""
        now = time.monotonic() if now is None else now
        stamp = sample.observed_at
        if sample.pool != self.pool:
            return
        if not _valid_time(stamp) or not _valid_time(now) or not 0 <= now - stamp <= self.max_age_s:
            self._limits.clear()
            return
        if self._last is not None:
            if stamp <= self._last:
                return
            if stamp - self._last > self.max_age_s:
                self._limits.clear()
        self._last = stamp
        budget = sample.usable_mib() - self.reserve_mib
        limit = 0
        for peak in self.peaks_mib:
            if peak > budget:
                break
            limit += 1
        self._limits.append(limit)

    def limit(self, *, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        if self._last is None or not _valid_time(now) or not 0 <= now - self._last <= self.max_age_s:
            return 0
        if len(self._limits) < self._limits.maxlen:
            return 0
        return min(self._limits)
