"""Pure scheduling decisions for a single sequential video generator.

The owner calls choose between blocks with an immutable snapshot. This module
never creates, mutates or releases a room. Times use one monotonic clock.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class Ready:
    session: int  # unique per open, even when the physical slot is reused
    geometry: tuple[int, int]
    position: int  # next latent frame, in multiples of three
    deadline: float  # when the last buffered frame stops covering playback
    changed: bool = False
    last_served: float = 0

    def __post_init__(self) -> None:
        if self.position < 0 or self.position % 3 or not math.isfinite(self.deadline):
            raise ValueError("invalid block or deadline")

    @property
    def phase(self) -> int:
        # The first three calls are filling history. At position nine a
        # recache still sees frame zero. The fast path starts at twelve.
        return min(self.position, 12)

    @property
    def group(self) -> tuple[tuple[int, int], int]:
        return self.geometry, self.phase


@dataclass(frozen=True)
class Decision:
    sessions: tuple[int, ...]
    predicted_finish: float
    slack: float
    overloaded: bool


def choose(
    ready: Sequence[Ready],
    now: float,
    predict: Callable[[Sequence[Ready]], float],
    *,
    maximum: int,
    reserve: float = 0.0,
) -> Decision | None:
    """Choose a compatible EDF prefix. Don't wait to fill a batch.

    EDF is earliest deadline first. Check the next excluded deadline too:
    a larger batch can make an incompatible stream miss its next block.
    When every prefix misses a deadline, recover useful frame throughput
    without skipping the earliest room. This is a local heuristic, not a
    schedulability guarantee.
    """
    if maximum < 1 or not math.isfinite(now) or not math.isfinite(reserve) or reserve < 0:
        raise ValueError("invalid bounds")
    if not ready:
        return None
    if len({r.session for r in ready}) != len(ready):
        raise ValueError("duplicate session")
    ordered = sorted(ready, key=lambda r: (r.deadline, r.last_served, r.session))
    head = ordered[0]
    compatible = [r for r in ordered if r.group == head.group][:maximum]

    def estimate(items: Sequence[Ready]) -> float:
        duration = predict(items)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("invalid estimated duration")
        return duration

    choices = []
    for size in range(1, len(compatible) + 1):
        batch = compatible[:size]
        duration = estimate(batch)
        finish = now + duration + reserve
        slack = head.deadline - finish
        rest = next((r for r in ordered if r not in batch), None)
        other_ok = rest is None or finish + estimate([rest]) <= rest.deadline
        decision = Decision(tuple(r.session for r in batch), finish, slack, slack < 0)
        # Prefer a feasible plan, then one meeting at least the head's
        # deadline. Within each category prefer more frames per second.
        choices.append(((slack >= 0, other_ok, size / duration, size), decision))
    return max(choices, key=lambda pair: pair[0])[1]


class Placement:
    """Plan row swaps, preserving every nonselected room's history.

    Called only on the single GPU thread. A failed move is fatal for the
    experiment. A row is released only after the worker has wiped it.
    """

    def __init__(self, capacity: int):
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self.rows: list[int | None] = [None] * capacity

    def bind(self, session: int) -> int:
        if session is None or session in self.rows or None not in self.rows:
            raise ValueError("occupied or duplicate")
        row = self.rows.index(None)
        self.rows[row] = session
        return row

    def release(self, session: int) -> None:
        self.rows[self.rows.index(session)] = None

    def pack(self, sessions: Sequence[int]) -> tuple[list[int], list[tuple[int, int]]]:
        """All selected rows occupy the prefix, in physical order.

        No swaps for a full batch or a pure change in deadline order.
        This keeps the storage addresses used by recorded GPU operations.
        """
        wanted = set(sessions)
        if (
            None in wanted
            or not wanted
            or len(wanted) != len(sessions)
            or not wanted.issubset(self.rows)
        ):
            raise ValueError("unknown or duplicate session")
        holes = [i for i in range(len(wanted)) if self.rows[i] not in wanted]
        extra = [i for i in range(len(wanted), len(self.rows)) if self.rows[i] in wanted]
        swaps = list(zip(holes, extra, strict=True))
        for i, j in swaps:
            self.rows[i], self.rows[j] = self.rows[j], self.rows[i]
        return [s for s in self.rows[: len(wanted)] if s is not None], swaps
