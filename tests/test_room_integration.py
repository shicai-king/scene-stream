"""Exercise the boundaries between room persistence, monitoring and allocation."""
import asyncio
import json
import threading
import time

import pytest

from longlive.rooms.admission import PoolSample, RoomAdmission
from longlive.rooms.manager import RoomManager
from longlive.rooms.schemas import ApiError, CreateRoom, PromptRequest
from longlive.rooms.store import MAX_CREATE_KEYS, RoomStore
from tests.test_rooms import FakeSource, create_live, settings, settle


def request(name):
    return CreateRoom(name=name, initial_prompt="test")


async def test_slow_storage_never_holds_allocation_lock_or_loses_a_concurrent_create(tmp_path):
    path = tmp_path / "rooms.json"
    manager = RoomManager(settings(4, room_store_path=str(path)), FakeSource)
    live = await create_live(manager, "first")
    entered, release = threading.Event(), threading.Event()
    save = manager.store.save
    writes = []

    def blocked(rooms, keys):
        writes.append([room.name for room in rooms])
        entered.set()
        assert release.wait(5), "Writing the directory blocked the event loop"
        return save(rooms, keys)

    manager.store.save = blocked
    second = asyncio.create_task(manager.create(request("second"), "second"))
    try:
        await settle(entered.is_set)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        # A new create can reserve while the previous save is stalled. Even
        # if the first HTTP client has gone away, do not cancel another write.
        rest = [asyncio.create_task(manager.create(request(n), n)) for n in ("third", "fourth")]
        await settle(lambda: manager.performance().active_rooms == 4)
        prompt = await manager.accept_prompt(
            live.config.id, PromptRequest(client_id="x", message_id="one", text="still live")
        )
        await settle(lambda: prompt.status == "sent")
        assert not any(t.done() for t in rest)
        assert len(writes) == 1
        assert manager.capacity().available_slots == 0
        release.set()
        views = await asyncio.gather(*rest)
        assert all(view.persisted and is_new for view, is_new in views)
        assert len(writes) == 2
    finally:
        release.set()
        await manager.shutdown()
    rooms, keys = RoomStore(str(path)).load()
    assert len(rooms) == 4 and set(keys) == {"first", "second", "third", "fourth"}
    assert "still live" not in path.read_text()


async def test_pool_and_configured_limits_are_visible_and_agree_with_admission():
    pool = RoomAdmission("one-device", (100, 200, 300), reserve_mib=0, recovery_samples=1)
    m = RoomManager(settings(3, active_limit=2), FakeSource, admission=pool)
    try:
        assert m.capacity().reject_reason == "POOL_LIMIT"
        await m.observe_pool(PoolSample("one-device", time.monotonic(), 300, 100, 0, True))
        room = await create_live(m)
        cap = m.performance().capacity
        assert cap.free_slots == 2 and cap.available_slots == 0 and cap.reject_reason == "POOL_LIMIT"
        with pytest.raises(ApiError) as exc:
            await m.create(request("b"), "b")
        assert exc.value.status == 429 and "显存" in exc.value.message
        assert room.state == "LIVE"
        await m.observe_pool(PoolSample("one-device", time.monotonic(), 300, 200, 100, True))
        assert m.performance().capacity.available_slots == 1
        await create_live(m, "b")
        assert m.capacity().reject_reason == "GENERATION_LIMIT"
    finally:
        await m.shutdown()
    assert m.capacity().free_slots == 3 and m.capacity().available_slots == 0
    assert m.performance().capacity.reject_reason == "SHUTTING_DOWN"


async def test_previous_failure_and_frame_cannot_affect_new_generation():
    class Traced(FakeSource):
        async def start(self, frame, error):
            self.frame, self.error = frame, error
            await super().start(frame, error)

    m = RoomManager(settings(1), Traced)
    try:
        room = await create_live(m)
        old = room.source
        _, viewer = await m.join(room.config.id)
        assert viewer.frame
        await m.stop(room.config.id)
        assert viewer.frame is None
        await settle(lambda: room.state == "STOPPED")
        await m.start(room.config.id)
        await settle(lambda: room.state == "LIVE")
        packet = viewer.frame
        await old.frame(b"old", {})
        await old.error("late")
        await m.stop(room.config.id, failed=True, expected_source=old)
        assert room.state == "LIVE" and room.source is not old and viewer.frame == packet
        assert m.performance().rooms[0].relay_frames == 1
    finally:
        await m.shutdown()


async def test_factory_failure_does_not_leave_a_reservation_stuck():
    def fail(*args):
        raise RuntimeError("no cleanup handle")

    m = RoomManager(settings(1), fail)
    try:
        view, _ = await m.create(request("x"), "one")
        await settle(lambda: m.room(view.id).state == "FAILED")
        cap = m.performance().capacity
        assert (cap.reserved_sessions, cap.quarantined_slots, cap.available_slots) == (0, 1, 0)
        assert cap.slots[0].reason == "source_init_failed"
    finally:
        await m.shutdown()


async def test_unknown_directory_version_is_never_overwritten(tmp_path):
    path = tmp_path / "rooms.json"
    content = '{"version": 2, "rooms": [{"id": "old"}]}'
    path.write_text(content)
    m = RoomManager(settings(1, room_store_path=str(path)), FakeSource)
    try:
        room = await create_live(m)
        assert not room.persisted and m.store.warning
        assert path.read_text() == content
    finally:
        await m.shutdown()


def test_disk_retries_are_bounded_and_must_belong_to_the_saved_room(tmp_path):
    path = tmp_path / "rooms.json"
    entry = {"id": "valid", "name": "a", "initial_prompt": "test"}
    keys = [{"key": str(i), "body": request("a").model_dump(), "room_id": "valid"}
            for i in range(MAX_CREATE_KEYS + 1)]
    keys.append({"key": "wrong", "body": request("another").model_dump(), "room_id": "valid"})
    path.write_text(json.dumps({"version": 1, "rooms": [entry], "create_keys": keys}))
    rooms, keys = RoomStore(str(path)).load()
    assert len(rooms) == 1 and len(keys) == MAX_CREATE_KEYS
    assert "0" not in keys and "wrong" not in keys and str(MAX_CREATE_KEYS) in keys
