"""CPU-only tests of the actual replay boundary. No model speed assertions."""

import asyncio
from types import SimpleNamespace
from pathlib import Path
import re
import json

import numpy as np
import pytest

from scripts.stream_lab.benchmark import Replay
from scripts.stream_lab.summarize import summarize


def replay():
    r = Replay(SimpleNamespace(rooms=2, lead=9, width=384, height=224, policy="dynamic"), None)
    r.engine = SimpleNamespace(reset=lambda key: True)
    return r


@pytest.mark.asyncio
async def test_reuse_and_late_compression_results():
    server = replay()
    room = await server.attach(0, 1)
    assert server.select() == [room]
    req = room.request()
    frames = {room.session: np.zeros((9, 224, 384, 3), dtype=np.uint8)}
    room.in_flight = 9
    await server.publish([room], [req], frames, {})
    await asyncio.wait_for(room.first.wait(), 1)
    assert room.receipts[0][1] == 0
    server.update(0, 8)
    server.update(0, 1)
    assert room.request().revision == 2
    assert len([e for e in server.events if e["event"] == "change"]) == 2
    await server.detach(room)
    new = await server.attach(0, 2)
    try:
        room.in_flight = 9
        await server.publish([room], [req], frames, {})
        assert new.frames.empty() and not new.first.is_set()
        assert server.events[-1]["event"] == "discard"
        assert not server.valid(room) and new.session != room.session
    finally:
        await server.detach(new)


def test_replay_counts_the_tail_gap_and_missed_revisions():
    trace = dict(
        events=[
            dict(event="start", config=dict(seconds=3, rooms=1), t=10),
            dict(event="change", session=1, revision=1, t=11),
            dict(event="change", session=1, revision=2, t=11.5),
            dict(
                event="batch",
                t=10,
                rooms=[{"position": 33}],
                changes=0,
                stages={"copy": 2},
                jpeg_ms=6,
                ms=188,
                swaps=0,
            ),
            dict(event="finish", planned=13, t=13),
            dict(event="retire", session=1, cleaned=True, t=14),
            dict(event="end"),
        ],
        rooms=[
            dict(
                session=1,
                seat=0,
                opened=4,
                closed=13.001,
                receipts=[[9, 0, 10], [10.125, 0, 10], [11, 0, 10], [11.625, 2, 10], [13, 3, 10]],
            )
        ],
    )
    result = summarize(trace, [dict(t=10, dev=[[12000, 93, 70, 212]])])
    assert result["slowest"] == 1
    assert result["missed"] == [[1, 1]]
    assert result["longest_ms"] == 1375
    assert result["update_p95_ms"] == 125
    assert result["full_quiet"]["sequential_work_ms"] == 194


def test_optimization_lesson_tracks_recorded_runs():
    root = Path(__file__).resolve().parents[1]
    page = (root / "longlive-optimization.html").read_text()
    runs = json.loads(re.search(r'<script id="opt-data"[^>]*>(.*?)</script>', page, re.S)[1])
    ref = json.loads((root / "results" / "v1-algorithms.json").read_text())["cohorts"]
    assert len(runs) == 3 and all(row.items() <= ref[k].items() for k, row in runs.items())
    assert not re.search(r'<(?:script|link|img|source)\b[^>]+(?:href|src)="https?://', page)
    assert "第二轮" in page and "停 40 毫秒" in page


@pytest.mark.asyncio
@pytest.mark.parametrize("overlap", [False, True])
async def test_compression_never_has_two_outstanding_groups(monkeypatch, overlap):
    import threading
    from scripts.stream_lab import benchmark
    from scripts.stream_lab.benchmark import Live

    server = replay()
    server.args.overlap = overlap
    server.args.prefetch = False
    server.args.lead = 18
    first = Live(1, 0, 0, 42)
    server.rooms = {0: first}
    entered = threading.Event()
    unblock = threading.Event()
    calls = []

    def render(req):
        calls.append(req[0].position)
        return {1: [None] * (9 if not req[0].position else 12)}, {}, 0

    def slow_pack(frames):
        entered.set()
        assert unblock.wait(3)
        return [b"image"] * len(frames)

    server.engine.generate = render
    monkeypatch.setattr(benchmark, "compress", slow_pack)
    task = asyncio.create_task(server.dispatch())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        for _ in range(30):
            if len(calls) >= 2:
                break
            await asyncio.sleep(0.003)
        assert calls == ([0, 3] if overlap else [0])
        assert len(server.packing) == 1
        assert first.in_flight + first.frames.qsize() <= 36
    finally:
        server.stop = True
        server.wake.set()
        unblock.set()
        await asyncio.wait_for(task, 2)
        await asyncio.gather(*list(server.packing))
    assert not first.in_flight
    assert first.frames.qsize() == (21 if overlap else 9)
    assert not server.failures


def test_screen_includes_drain_and_waiting_for_prompts():
    from scripts.stream_lab.summarize import playback_screen

    r = dict(session=1, opened=0, closed=50, receipts=[[i / 20, 0, 90] for i in range(400)])
    trace = dict(rooms=[r], events=[])
    assert playback_screen(trace, 1, 10) == {"recovering": 2, "ready": 4}
    # Fast delivery but running out of previously generated pictures.
    r["depths"] = [[0, 21], [5.5, 3]]
    assert playback_screen(trace, 1, 10) == {"slow": 5, "recovering": 1}
    baseline = []
    assert playback_screen(trace, 1, 10, history=baseline, include_depth=False) == {
        "recovering": 2,
        "ready": 4,
    }
    assert (
        len(baseline) == 6
        and baseline[0][:3] == [5, "recovering", 20]
        and baseline[-1][:2] == [10, "ready"]
    )
    r["depths"] = [[0, 21], [5.5, 9]]
    assert playback_screen(trace, 1, 10) == {"recovering": 2, "ready": 4}
    trace["events"].append(dict(event="change", session=1, revision=1, t=3.1))
    assert playback_screen(trace, 1, 10) == {"slow": 6}


def test_measured_lesson_tables_and_unedited_jpeg_samples():
    import base64
    import hashlib
    from html.parser import HTMLParser
    import io

    from PIL import Image

    root = Path(__file__).resolve().parents[1]
    page = (root / "longlive-optimization.html").read_text()
    recorded = json.loads((root / "results" / "streaming.json").read_text())
    runs = recorded["runs"]

    def embedded(kind):
        return json.loads(
            re.search(
                r'<script type="application/json" id="' + kind + r'">(.*?)</script>', page, re.S
            )[1]
        )

    traces = embedded("measure-traces")
    assert set(traces) == {"native8a", "steady8a", "steady6a"}
    for key, sequence in traces.items():
        assert sequence == runs[key]["speed_trace"] and len(sequence) == 176
        assert [t[0] for t in sequence] == list(range(5, 181))
    options = embedded("capacity-live")
    assert options.keys() == runs.keys()
    for key, option in options.items():
        actual = runs[key]
        assert option.pop("rooms") == actual["config"]["rooms"]
        assert option.pop("missed") == len(actual["missed"])
        assert option.items() <= actual.items()
    isolation = recorded["isolation_optimized"]
    assert isolation["jpeg"] == {"equal": 291, "total": 291}
    assert isolation["early_releases"] == 4
    assert sum(r["equal"] for r in isolation["released_text"]) == 25
    assert all(r["equal"] == r["total"] for r in isolation["released_text"])
    assert [
        (t, before, after) for t, session, before, after in runs["small5a"]["drain_events"]
    ] == [(73, 24, 8)] + [(101, 16, 0)] * 5
    assert runs["small6a"]["peak_mib"] - runs["small6b"]["peak_mib"] == 432
    assert runs["small6a"]["peak_mib"] - runs["small6c"]["peak_mib"] == 174
    check = recorded["allocator_check"]
    assert {v["torch"] for v in check.values()} == {recorded["readme"]["runtime"]["torch"]}
    assert {k: v["expandable_segments"] for k, v in check.items()} == {
        "default": False,
        "PYTORCH_ALLOC_CONF": False,
        "PYTORCH_CUDA_ALLOC_CONF": True,
    }
    for label in ("small6a", "small6b", "small6c", "small6d"):
        row = runs[label]
        assert bool(row["early_releases"]) == (label in ("small6c", "small6d"))
        assert row["allocator_expandable"] is (True if label == "small6d" else None)
        assert 0 < row["torch_peak_mib"] <= row["torch_reserved_peak_mib"] <= row["peak_mib"]
        assert 0 < row["longest_live_sample_gap_s"] <= row["longest_sample_gap_s"]
        assert f"{row['peak_mib']:,} MiB" in page
    assert [
        (sec, fps) for sec, state, fps, _ in runs["small6d"]["speed_trace"] if state == "slow"
    ] == [(sec, 19.4) for sec in range(72, 77)]
    assert recorded["managed"]["posts"] == [
        ["/api/v1/pipeline/load", False],
        ["/api/v1/webrtc/offer", True],
    ]
    assert runs["steady8a"]["full_quiet"]["sequential_work_ms"] == 690.71
    compared = recorded["comparison"]["variants"]
    assert len(compared) == 4
    for row in compared:
        assert f"{row['median']['ms']:.1f} 毫秒" in page
    assert all(r["identical"] == r["total"] == 2280 for r in compared[1:])

    by_seq = {int(f["seq"]): f["sha256"] for f in runs["native8a"]["examples"]}

    class Evidence(HTMLParser):
        def __init__(self):
            super().__init__()
            self.table = self.run = None
            self.samples = set()
            self.paired = set()
            self.rates = {}

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "table":
                self.table = attrs.get("data-table")
            if tag == "tr" and self.table == "rate":
                self.run = attrs.get("data-run")
                if self.run:
                    assert self.run in runs
                    self.rates[self.run] = []
            if tag == "img" and "data-origin" in attrs:
                run = attrs["data-origin"]
                expected = next(r["sha256"] for r in runs[run]["examples"] if r["seq"] == 466)
                buf = base64.b64decode(attrs["src"].split(",", 1)[1], validate=True)
                assert hashlib.sha256(buf).hexdigest() == expected
                self.paired.add(run)
            if tag == "img" and "data-seq" in attrs:
                seq = int(attrs["data-seq"])
                buf = base64.b64decode(attrs["src"].split(",", 1)[1], validate=True)
                assert hashlib.sha256(buf).hexdigest() == by_seq[seq]
                with Image.open(io.BytesIO(buf)) as picture:
                    picture.load()
                    assert picture.size == (384, 224)
                assert seq not in self.samples
                self.samples.add(seq)

        def handle_endtag(self, tag):
            if tag == "tr":
                self.run = None

        def handle_data(self, data):
            if self.run and data.strip():
                self.rates[self.run].append(data.strip())

    parser = Evidence()
    parser.feed(page)
    assert {465, 466, 490, 586} <= parser.samples
    assert parser.paired == {"steady8a", "native8a"}
    assert runs["steady8a"]["examples"][1]["seq"] == 418
    assert [r["sha256"] for r in runs["native8a"]["examples"]] == [
        r["sha256"] for r in runs["ahead8a"]["examples"]
    ]
    assert {"steady6a", "steady8a", "pipe8a", "native8a", "ahead8a"} <= parser.rates.keys()
    assert parser.rates.keys() == runs.keys()
    for key, cells in parser.rates.items():
        row = runs[key]
        assert row["config"]["seconds"] == 180
        assert sum(row["speed_checks"].values()) == 176
        assert row["cleanups"] == len(row["streams"])
        assert cells[1:] == [
            f"{row['slowest']:.2f} 帧/秒",
            f"{row['longest_ms']:,.0f} 毫秒",
            f"{row['update_p95_ms'] / 1000:.2f} 秒",
            f"{row['peak_mib'] / 1024:.2f} GiB",
        ]


def test_dynamic_profile_keeps_room_transport_and_budget(capsys, monkeypatch):
    from longlive.calibration import Card
    from scripts import room_capacity

    measured = json.loads((room_capacity.ROOT / "results" / "streaming.json").read_text())
    card = Card(name=measured["card"], total_mib=measured["total_mib"], free_mib=80000)
    monkeypatch.setattr(room_capacity, "device", lambda index: card)

    def options(*args):
        room_capacity.main(["--streaming", "--json", *args])
        return {r["run"]: r for r in json.loads(capsys.readouterr().out)["options"]}

    records = options("--gpu", "0", "--budget-mib", "40960", "--rooms", "8")
    assert records["native8a"]["viewers_per_room"] == 1
    assert records["native8a"]["engine"] == "shared-stream-local-jpeg"
    assert records["native8a"]["verdict"] == "observed"
    assert records["pipe8a"]["verdict"] == "slow"
    assert "steady6a" not in records
    assert options("--gpu", "0", "--budget-mib", "32768")["native8a"]["verdict"] == "retest_budget"
    hypothetical = options("--gib", "16")
    assert hypothetical["small3a"]["verdict"] == "retest_card"
    assert hypothetical["native8a"]["verdict"] == "tight"
    assert hypothetical["small6a"]["verdict"] == "tight"
    assert hypothetical["small6b"]["verdict"] == "retest_card"
    assert hypothetical["small6b"]["margin_mib"] == 1027
    assert hypothetical["small6c"]["verdict"] == "tight"
    assert hypothetical["small6d"]["verdict"] == "retest_card"
    assert hypothetical["small6d"]["margin_mib"] == 1287
    assert options("--gib", "16", "--reserve-mib", "1288")["small6d"]["verdict"] == "tight"
    assert options("--gpu", "0", "--budget-mib", "16384")["small6b"]["verdict"] == "observed"
    assert not options("--gib", "40", "--rooms", "9")
    with pytest.raises(SystemExit):
        room_capacity.main(["--gib", "16", "--streaming", "--data", "custom.json"])


def test_reject_unmatched_dynamic_profiles():
    from scripts.stream_lab.profiles import profiles

    measured = json.loads(
        (Path(__file__).resolve().parents[1] / "results" / "streaming.json").read_text()
    )
    for data in (None, {}, dict(measured, viewers_per_room=2), dict(measured, runs={"bad": {}})):
        with pytest.raises(ValueError):
            profiles(data)
    measured["runs"]["native8a"]["cleanups"] -= 1
    with pytest.raises(ValueError):
        profiles(measured)


def test_allocator_switch_is_explicit_and_detects_conflicts(monkeypatch):
    from scripts.stream_lab.allocator_check import (
        CUDA_KEY,
        GENERIC_KEY,
        SETTING,
        enable_expansion,
        settings,
    )
    import sys

    monkeypatch.delenv(CUDA_KEY, raising=False)
    monkeypatch.delenv(GENERIC_KEY, raising=False)
    enable_expansion()
    assert __import__("os").environ[CUDA_KEY] == SETTING
    monkeypatch.setenv(GENERIC_KEY, "other")
    with pytest.raises(ValueError):
        enable_expansion()

    def snapshot():
        return {"allocator_settings": {"expandable_segments": enabled}, "segments": ["not logged"]}

    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(
            cuda=SimpleNamespace(memory=SimpleNamespace(_snapshot=snapshot)), __version__="test"
        ),
    )
    for enabled in [False, True]:
        assert settings() == {"torch": "test", "expandable_segments": enabled}
    enabled = "true"
    with pytest.raises(ValueError):
        settings()
