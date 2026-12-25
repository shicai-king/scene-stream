"""No model or network access. Exercise private shared model ownership and controls."""

import asyncio
from types import SimpleNamespace

import pytest

from longlive.rooms.config import WorkerConfig
from longlive.consistency import control
from longlive.serving.pool import MAX_BUFFER, Pool
from longlive.serving.shared import demo_settings
from longlive.prompts import PROMPTS


class Votes:
    evaluations = 0

    def vote(self, image, texts):
        self.evaluations += 1
        return image


def test_latest_correction_is_bounded_and_prompt_specific():
    observer = Votes()
    s = control.Stream(1, 42, "residual")
    for _ in range(5):
        r = s.prepare(None, observer, PROMPTS[1], 20)
        s.finish(observer, 0)
    assert r.position == 12
    assert not s.correct and not observer.evaluations
    s.prepare(None, observer, PROMPTS[9], 20)
    s.finish(observer, 0)
    s.prepare(None, observer, PROMPTS[1], 20)
    assert not s.correct and s.revision == 3
    s.finish(observer, 0)
    s.prepare(None, observer, PROMPTS[1], 13)
    assert not s.correct
    s.finish(observer, 0)
    s.prepare(None, observer, PROMPTS[1], 14)
    assert s.correct
    s.finish(observer, 0)
    s.prepare(None, observer, PROMPTS[1], 20)
    assert not s.correct and observer.evaluations == 3


def test_keeps_independent_rng_when_engine_repacks():
    class Scratch:
        def __init__(self, seed):
            self.random = [seed]

        def __call__(self, engine, items, qs, x):
            assert self.sessions == (8, 2)
            assert self.random == [82, 11]
            return self.random[self.row]

    a = control.Stream(2, 11, guide=Scratch(11))
    b = control.Stream(8, 82, guide=Scratch(82))
    a.correct, b.correct = True, False
    assert control.corrections([a, b])(None, [b, a], None, None) == 11
    assert a.guide.random == [11] and b.guide.random == [82]


def test_shared_is_not_a_scope_configuration():
    settings = demo_settings()
    assert len(settings.workers) == 2
    assert all(s.backend == "shared" for s in settings.workers)
    assert settings.allowed_origins == []
    with pytest.raises(ValueError):
        WorkerConfig(id="slot", backend="shared")


async def test_group_respects_buffer_and_verifies_cleanup():
    pool = Pool(SimpleNamespace(index=0, sample=lambda: (15.3, 50)))
    pool.manager = SimpleNamespace(rooms={})
    pool.healthy = True
    a, b = [pool.factory(c, None, "sample") for c in demo_settings().workers]
    for s in (a, b):
        pool.bind(s)
    a.queue.extend([(b"x", {})] * MAX_BUFFER)
    b.queue.extend([(b"x", {})] * 7)
    pool.device.reader = asyncio.StreamReader()
    pool.device.reader.feed_data(b"1" * 9)

    async def request(kind, **kw):
        if kind == "released":
            return {"id": kw["id"]}
        assert kw["minimum"] == 7
        assert [item["id"] for item in kw["rows"]] == [2]
        return dict(
            sizes={"2": [1] * 9},
            decisions={"2": dict(evaluations=0, corrected=False)},
            total_ms=217,
        )

    pool.request = request
    assert await pool.tick()
    assert b.pos == 3 and a.pos == 0 and len(b.queue) == 16
    with pytest.raises(RuntimeError, match="buffer"):
        a.commit({"pos": 0, "fresh": False}, [b"extra"], {})
    stopping = asyncio.create_task(b.stop())
    await asyncio.sleep(0)
    assert not stopping.done()
    assert await pool.tick()
    assert await stopping
    assert b.session not in pool.members
    b.commit({"pos": 3}, [b"old"], {})
    assert not b.queue


async def test_no_viewer_does_not_instantly_start_a_new_shot():
    pool = Pool(None)
    s = pool.factory(demo_settings().workers[0], None, "a fox")
    s.pos = 303
    now = s.last_active
    assert not s.snapshot(now + 65, True)["fresh"]
    assert not s.snapshot(now + 66, False)["fresh"]
    assert s.snapshot(now + 126, False)["fresh"]
    assert s.pos == 303 and not s.closing


async def test_sending_new_text_during_generation_does_not_relabel_old_frames():
    pool = Pool(None)
    pool.healthy = True
    source = pool.factory(demo_settings().workers[0], None, PROMPTS[1])
    pool.bind(source)
    ready = source.snapshot(source.last_active, True)
    await source.send_prompt(PROMPTS[5])
    await source.send_prompt(PROMPTS[9])
    source.commit(ready, [b"old"] * 9, {"evaluations": 0, "corrected": False})
    assert len(source.queue) == 9 and source.applied == PROMPTS[1]
    rerun = source.snapshot(source.last_active, True)
    assert rerun["text"] == PROMPTS[9]
    source.commit(rerun, [b"new"] * 12, {"evaluations": 1, "corrected": False})
    assert source.queue[0][1]["scans"] == 0 and source.queue[-1][1]["scans"] == 1
    with pytest.raises(RuntimeError, match="stale"):
        source.commit(rerun, [b"late"], {})


def test_published_streaming_measurements():
    from experiments.verify import verify

    facts = verify()
    assert facts["subject_hits"]["plain"] == [19, 31]
    assert facts["subject_hits"]["both"] == [32, 32]
    assert facts["browser_frames"] == 8437
    assert facts["regular_saving_percent"] == 12.1
