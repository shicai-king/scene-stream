"""The speed gate adds a second independent requirement to calibrated memory."""

import asyncio
import time
from dataclasses import replace

import pytest

from longlive.rooms.admission import PlaybackWindow, PoolSample, RoomAdmission
from longlive.rooms.manager import RoomManager
from longlive.rooms.schemas import ApiError, CreateRoom
from tests.test_rooms import FakeSource, create_live, settings


def sample(t, streams=1, **changes):
    window = PlaybackWindow(t, streams, 5, 20 if streams else 0, 70 if streams else 0)
    return PoolSample("gpu-a", t, 24000, 12500, 10000, True, playback=replace(window, **changes))


def gate(count=3):
    return RoomAdmission("gpu-a", (11000, 14000, 16000), target_fps=20, recovery_samples=count)


@pytest.mark.parametrize(
    "values",
    [
        {"slowest_fps": 19.49},
        {"longest_gap_ms": 501},
        {"update_p95_ms": 2500.01},
        {"max_buffer_loss": 13},
        {"oldest_pending_ms": 2501},
        {"missed_updates": 1},
        {"seconds": 4.9},
        {"longest_gap_ms": float("nan")},
        {"slowest_fps": True},
        {"oldest_pending_ms": float("inf")},
        {"max_buffer_loss": -1},
        {"ended_at": 0},
        {"ended_at": 10.01},
        {"slowest_fps": None},
        {"streams": True},
    ],
)
def test_withdraws_new_capacity_on_pressure_or_bad_telemetry(values):
    g = gate(1)
    g.observe(sample(9), now=9)
    assert g.limit(now=9) == 2
    g.observe(sample(10, **values), now=10)
    assert g.limit(now=10) == 0


def test_distinct_windows_bound_expansion_in_both_directions():
    g = gate()
    for t in [0, 1, 2]:
        g.observe(sample(t, ended_at=0), now=t)
    assert g.limit(now=2) == 0
    for t in [3, 4]:
        g.observe(sample(t, slowest_fps=19.5, longest_gap_ms=500, max_buffer_loss=12), now=t)
    assert g.limit(now=4, running=1) == 2
    assert g.limit(now=4, running=0) == 0
    g.observe(replace(sample(5), free_mib=4000), now=5)
    assert g.limit(now=5) == 1
    g.observe(replace(sample(6), playback=None), now=6)
    assert g.limit(now=6) == 0
    for t in [7, 8, 9]:
        g.observe(sample(t, streams=2), now=t)
    assert g.limit(now=9) == 3
    assert g.limit(now=12.01) == 0
    g.observe(sample(13), now=13)
    assert g.limit(now=13) == 0


def test_memory_does_not_freshen_speed():
    g = gate(1)
    g.observe(sample(1), now=1)
    g.observe(sample(3, ended_at=1), now=3)
    assert g.limit(now=4.1) == 0
    for invalid in (-1, 0, True, float("nan")):
        with pytest.raises(ValueError):
            RoomAdmission("x", (1,), target_fps=invalid)


@pytest.mark.asyncio
async def test_manager_reserves_once_per_healthy_increment_and_keeps_playing():
    m = RoomManager(settings(4), FakeSource, admission=gate(1))
    try:
        await m.observe_pool(sample(time.monotonic(), streams=0))
        assert m.capacity().available_slots == 1
        first = await create_live(m, "first")
        assert m.capacity().available_slots == 0
        await m.observe_pool(sample(time.monotonic(), slowest_fps=15))
        assert first.state == "LIVE" and m.capacity().available_slots == 0
        replay, created = await m.create(
            CreateRoom(name="first", initial_prompt="initial"), "first"
        )
        assert not created and replay.id == first.config.id
        await m.observe_pool(sample(time.monotonic()))
        results = await asyncio.gather(
            *[m.create(CreateRoom(name=str(i), initial_prompt="snow"), str(i)) for i in range(8)],
            return_exceptions=True,
        )
        assert sum(isinstance(x, ApiError) and x.status == 429 for x in results) == 7
        assert m.capacity().available_slots == 0
    finally:
        await m.shutdown()
