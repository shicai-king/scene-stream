"""Software tests only. Memory and time are synthetic, never benchmark data."""
import asyncio
import time

import pytest

from longlive.rooms.admission import PoolSample, RoomAdmission
from longlive.rooms.manager import RoomManager
from longlive.rooms.schemas import ApiError, CreateRoom
from tests.test_rooms import FakeSource, create_live, settings, settle


def sample(t, *, free=9000, owned=6000, cap=None, ok=True, pool="test"):
    return PoolSample(pool, t, 16000, free, owned, ok, cap)


def gate(**kw):
    return RoomAdmission("test", (10000, 12000, 14000), reserve_mib=1000, **kw)


def test_growth_requires_distinct_fresh_samples_and_pressure_is_immediate():
    g = gate()
    for t in (0, 1, 1, 0):
        g.observe(sample(t), now=1)
    assert g.limit(now=1) == 0
    g.observe(sample(2), now=2)
    assert g.limit(now=2) == 3
    # Usable memory includes the pool's existing allocations exactly once.
    g.observe(sample(3, free=7000), now=3)
    assert g.limit(now=3) == 2
    g.observe(sample(4, cap=11999), now=4)
    assert g.limit(now=4) == 1
    g.observe(sample(5, ok=False), now=5)
    for t in (6, 7):
        g.observe(sample(t), now=t)
        assert g.limit(now=t) == 0
    g.observe(sample(8), now=8)
    assert g.limit(now=8) == 3
    assert g.limit(now=12) == 0
    g.observe(sample(12), now=12)
    assert g.limit(now=12) == 0


@pytest.mark.parametrize("change", [
    {"free": 10001}, {"free": -1}, {"owned": -1}, {"free": float("nan")},
    {"owned": True}, {"cap": -100}, {"cap": 0}, {"cap": float("inf")}, {"pool": "other"},
])
def test_invalid_or_foreign_reading_cannot_admit(change):
    g = gate(recovery_samples=1)
    g.observe(sample(1, **change), now=1)
    assert g.limit(now=1) == 0


@pytest.mark.parametrize("stamp", [float("nan"), float("inf"), -10, 16, "10", None, False])
def test_old_or_future_observation_is_not_evidence(stamp):
    g = gate(recovery_samples=1)
    g.observe(sample(stamp), now=10)
    assert g.limit(now=10) == 0


def test_invalid_local_clocks_cannot_make_samples_look_recent():
    g = gate(recovery_samples=1)
    g.observe(sample(0), now=0)
    assert g.limit(now=0) == 3
    assert not g.limit(now=True)
    g.observe(sample(1), now="1")
    assert not g.limit(now=1)
    with pytest.raises(ValueError):
        gate(max_age_s=True)


def test_nonmonotone_measurements_require_every_intermediate_size_to_fit():
    g = RoomAdmission("test", (10000, 15100, 13000), reserve_mib=1000, recovery_samples=1)
    g.observe(sample(0), now=0)
    assert g.limit(now=0) == 1
    with pytest.raises(ValueError):
        RoomAdmission("test", ())
    with pytest.raises(ValueError):
        gate(max_age_s=float("inf"))


async def test_manager_load_shedding_keeps_live_stream_and_retries():
    m = RoomManager(settings(4, active_limit=2), FakeSource, admission=gate(recovery_samples=1))
    assert m.capacity().available_slots == 0
    await m.observe_pool(sample(time.monotonic()))
    assert m.capacity().available_slots == 2
    first = await create_live(m, "a")
    await m.observe_pool(sample(time.monotonic(), ok=False))
    assert m.capacity().available_slots == 0 and m.capacity().effective_limit == 1
    room, viewer = await m.join(first.config.id)
    assert viewer.frame and room.source is first.source
    await m.leave(room, viewer)
    assert first.state == "LIVE"
    replay, created = await m.create(CreateRoom(name="a", initial_prompt="initial"), "a")
    assert replay.id == first.config.id and not created
    with pytest.raises(ApiError) as exc:
        await m.create(CreateRoom(name="b", initial_prompt="new"), "b")
    assert exc.value.status == 429
    await m.observe_pool(sample(time.monotonic()))
    assert m.capacity().available_slots == 1
    await create_live(m, "b")
    await m.shutdown()


async def test_pending_reservations_and_quarantines_consume_the_envelope():
    config = settings(5)
    config.workers[0].fail_reset = True
    m = RoomManager(config, FakeSource, admission=gate(recovery_samples=1))
    await m.observe_pool(sample(time.monotonic(), cap=13000))
    calls = [m.create(CreateRoom(name=str(i), initial_prompt="snow"), str(i)) for i in range(15)]
    results = await asyncio.gather(*calls, return_exceptions=True)
    assert sum(isinstance(x, ApiError) and x.status == 429 for x in results) == 13
    await settle(lambda: m.capacity().active_sessions == 2)
    await m.stop(results[0][0].id)
    assert m.capacity().resetting_slots == 1 and not m.capacity().available_slots
    await settle(lambda: m.capacity().quarantined_slots == 1)
    assert m.capacity().available_slots == 0
    await m.observe_pool(sample(time.monotonic()))
    assert m.capacity().available_slots == 1
    await m.shutdown()
