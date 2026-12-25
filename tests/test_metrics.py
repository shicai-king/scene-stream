import time

from fastapi.testclient import TestClient

from longlive.rooms.app import create_app
from longlive.rooms.manager import RoomManager
from longlive.rooms.metrics import RoomMetrics, ViewerRenderSample
from longlive.rooms.schemas import PromptRequest
from tests.test_rooms import FakeSource, create_live, settings, settle


def test_bounded_metrics_and_terminal_prompt_deduplication():
    metrics = RoomMetrics()
    for i in range(800):
        metrics.frame(i / 100)
    assert len(metrics.relay_times) <= 512
    assert 99 <= metrics.relay_fps(7.99) <= 101
    assert metrics.relay_fps(20) == 0
    for i in range(300):
        metrics.accept(str(i), 1.0)
        metrics.finish(str(i), 'sent', 1.5)
        metrics.finish(str(i), 'sent', 1.6)
    summary = metrics.prompt_summary()
    assert summary['accepted'] == summary['sent'] == 300
    assert summary['pending'] == 0
    assert summary['send_latency_samples'] == 256
    assert summary['send_latency_mean_ms'] == summary['send_latency_p95_ms'] == 500


def test_viewer_render_samples_are_independent_and_validate_input():
    sample = ViewerRenderSample()
    sample.observe(10, 1)
    assert sample.current(1, 25) is None
    sample.observe(50, 3)
    assert sample.current(3, 25) == 20
    sample.observe('not a count', 4)
    assert sample.current(4, 25) == 20
    assert sample.current(30, 25) is None
    sample.observe(0, 31)  # New browser generation run.
    assert sample.current(31, 25) is None
    sample.observe(10**9 + 1, 32)
    assert sample.count == 0


async def test_metrics_capture_per_room_prompt_outcomes_and_viewer_rates():
    manager = RoomManager(settings(), FakeSource)
    try:
        a = await create_live(manager, 'a')
        b = await create_live(manager, 'b')
        _, viewer1 = await manager.join(a.config.id)
        _, viewer2 = await manager.join(a.config.id)
        now = time.monotonic()
        for viewer, count in [(viewer1, 20), (viewer2, 40)]:
            viewer.render_sample.observe(0, now-2)
            viewer.render_sample.observe(count, now)
        a.metrics.frame(now-.1)
        a.metrics.frame(now)
        request1 = PromptRequest(client_id='c', message_id='1', text='PRIVATE-test-prompt')
        request2 = PromptRequest(client_id='c', message_id='2', text='second')
        first = await manager.accept_prompt(a.config.id, request1)
        second = await manager.accept_prompt(a.config.id, request2)
        await manager.accept_prompt(a.config.id, request2)  # retry must not increment
        await settle(lambda: second.status == 'sent')
        assert first.status == 'superseded'
        report = manager.performance()
        rows = {r.room_id:r for r in report.rooms}
        assert report.total_viewers == 2 and report.active_rooms == 2
        assert rows[a.config.id].viewer_render_fps_mean == 15
        assert rows[a.config.id].viewer_render_samples == 2
        assert rows[a.config.id].relay_fps is not None
        metrics = rows[a.config.id].prompts
        assert (metrics.accepted, metrics.sent, metrics.superseded, metrics.pending) == (2, 1, 1, 0)
        assert metrics.send_latency_mean_ms is not None
        assert rows[b.config.id].prompts.accepted == 0
        assert 'PRIVATE-test-prompt' not in report.model_dump_json()
        await manager.stop(a.config.id)
        await settle(lambda: a.state == 'STOPPED')
        stopped = next(r for r in manager.performance().rooms if r.room_id == a.config.id)
        assert stopped.source_fps is None and stopped.relay_fps is None
        assert stopped.prompts.accepted == 2
    finally:
        await manager.shutdown()


async def test_pending_prompt_accounted_for_when_room_stops():
    manager = RoomManager(settings(1), FakeSource)
    try:
        room = await create_live(manager)
        msg = await manager.accept_prompt(room.config.id, PromptRequest(client_id='c',message_id='m',text='a'))
        await manager.stop(room.config.id)
        await settle(lambda: room.state == 'STOPPED')
        assert msg.status == 'failed'
        metrics = manager.performance().rooms[0].prompts
        assert (metrics.accepted, metrics.failed, metrics.pending) == (1,1,0)
    finally:
        await manager.shutdown()


async def test_metrics_measure_expiry_separately():
    manager = RoomManager(settings(1,prompt_ttl_s=.001), FakeSource)
    try:
        room = await create_live(manager)
        msg = await manager.accept_prompt(room.config.id, PromptRequest(client_id='c',message_id='m',text='a'))
        await settle(lambda: msg.status == 'expired')
        stats = manager.performance().rooms[0].prompts
        assert stats.expired == 1 and stats.sent == 0 and stats.send_latency_samples == 0
    finally:
        await manager.shutdown()


def test_metrics_api_reports_empty_service_without_raw_content():
    config = settings(1)
    with TestClient(create_app(config, RoomManager(config, FakeSource))) as client:
        response = client.get('/api/v1/metrics')
        assert response.status_code == 200
        data = response.json()
        assert data['rooms'] == [] and data['active_rooms'] == data['total_viewers'] == 0
        assert len(data['capacity']['slots']) == 1
        assert data['uptime_s'] >= 0 and data['sampled_at_utc']
