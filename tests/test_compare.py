"""Private comparison page, state machine and evidence checks without using a GPU."""

import asyncio
import json
from pathlib import Path
import struct
from types import SimpleNamespace

import numpy as np
import pytest

from demo.compare import worker
from longlive.consistency.policy import Check, candidates
from demo.compare.serve import trusted
from demo.compare.session import Session, Viewer, pack, prompt, settings
from longlive.inference import encoding
from longlive.prompts import PROMPTS, prompt_text


def test_local_connection_and_form():
    assert trusted("127.0.0.1:18786", "http://127.0.0.1:18786")
    assert trusted("localhost:18786", "http://localhost:18786")
    for value in ["", "null", "http://external.invalid", "http://127.0.0.1:18787"]:
        assert not trusted("127.0.0.1:18786", value)
    assert not trusted("127.0.0.1.example:18786")
    assert not trusted("host:18786", "http://host:18786")
    assert not trusted("user@localhost:1234")
    assert prompt({"text": "  一条   鱼\n"}) == "一条 鱼"
    for text in [123, "\x00", "   ", "x" * 481]:
        with pytest.raises(ValueError):
            prompt({"text": text})
    for seed in [0.2, -1, 2**31, False]:
        with pytest.raises(ValueError):
            settings({"seed": seed, "mode": "direct"})
    assert settings({"seed": 0, "mode": "observe"}) == {"seed": 0, "mode": "observe"}


def test_visual_candidates_and_numerical_replay_are_separate():
    assert prompt_text(4) == PROMPTS[4]
    assert prompt_text("4") == "4"
    names, texts, target = candidates(PROMPTS[4], PROMPTS[8])
    assert len(texts) == 9 and names[target] == "海龟" and "sea turtle" in texts[target]
    assert candidates("test", PROMPTS[1])[1:] == (("test", PROMPTS[1]), 1)
    assert candidates(PROMPTS[0], "new")[1:] == ((PROMPTS[0], "new"), 1)


def test_no_hindsight_and_no_repeating_a_correction():
    c = Check(1)
    assert not c.begin(20)
    c.see(0)
    assert not c.begin(13)
    assert not c.begin(16)  # no second vote
    c.see(0)
    assert c.begin(14) and not c.wanted
    assert not c.begin(14)
    with pytest.raises(RuntimeError):
        c.see(1)
    c = Check(1)
    for _ in range(3):
        c.see(0)
        assert not c.begin(13)
    assert not c.wanted
    c = Check(1)
    c.see(1)
    assert not c.wanted and not c.begin(15)


class DummyEngine:
    def __init__(self):
        self.calls = []
        self.cleaned = []

    def generate(self, reqs, *, correction):
        a, b = reqs
        assert (a.session, b.session) == (1, 2)
        assert (a.seed, a.prompt, a.position, a.revision) == (
            b.seed,
            b.prompt,
            b.position,
            b.revision,
        )
        row = correction.row if correction else None
        self.calls.append(row)
        size = 9 if not a.position else 12
        # Test sentinel values only. They are never sent to a real browser.
        return {i: np.full(size, i) for i in (1, 2)}, {"correction": 10.1}, 0

    def reset(self, s):
        self.cleaned.append(s)
        return True


def test_two_rows_see_one_order_and_reject_stale_corrections(monkeypatch):
    monkeypatch.setattr(worker, "Guidance", lambda seed: SimpleNamespace(row=None))
    monkeypatch.setattr(
        encoding, "native_jpeg", lambda values: [bytes([v]) for v in values]
    )
    engine = DummyEngine()
    clip = SimpleNamespace(vote=lambda *args: 0)
    pair = worker.Pair(engine, clip)

    def go(key, rev, epoch=1, mode="observe"):
        block, items = pair.step(
            dict(
                epoch=epoch,
                seed=46,
                mode=mode,
                text=PROMPTS[key],
                revision=rev,
                buffer=14,
            )
        )
        assert list(items) == [(b"\x01", b"\x02")] * block["n"]
        return block

    assert go(4, 1)["examined"] == 0
    first = go(8, 2)
    assert first["before"]["guess"] is None
    assert first["after"]["guess"] == "红狐"
    assert first["after"]["pending"]
    # A newer request replaces the pending vote before it may be used.
    assert go(0, 3)["after"]["matched"]
    go(0, 3)
    go(8, 4)
    corrected = go(8, 4)
    assert corrected["at"] == [None, 58] and corrected["cost"] == [None, 10]
    assert go(8, 4)["totals"] == [0, 1]
    assert engine.calls == [None, None, None, None, None, 1, None]
    reinit = go(4, 5, 2, "both")
    assert reinit["seq"] == 0 and reinit["totals"] == [0, 0]
    assert engine.cleaned == [1, 2]
    assert go(8, 6, 2, "both")["at"] == [10, None]
    assert go(8, 6, 2, "both")["at"] == [10, 22]
    go(1, 7, 3, "direct")
    assert go(8, 8, 3, "direct")["at"] == [None, 10]
    assert engine.calls[-5:] == [None, 0, 1, None, 1]


def test_shared_frame_is_one_atomic_packet():
    v = Viewer()
    first = pack({"seq": 1}, b"left", b"right")
    final = pack({"seq": 2}, b"abcdef", b"1234")
    v.set_frame(first)
    v.set_frame(final)
    n, k = struct.unpack("!II", v.frame[:8])
    assert json.loads(v.frame[8 : 8 + n]) == {"seq": 2}
    assert v.frame[8 + n : 8 + n + k] == b"abcdef"
    assert v.frame[8 + n + k :] == b"1234"


class Empty:
    index = None
    blocked = False
    opens = 0
    closes = 0

    async def open(self, event):
        self.opens += 1
        await event.wait()

    async def close(self):
        self.closes += 1

    def sample(self):
        return 0, 0


@pytest.mark.asyncio
async def test_duplicate_command_one_allocation_and_cleanup():
    device = Empty()
    session = Session(device)
    msg = dict(
        action="start", epoch=0, text="fox", mode="both", seed=42, id="client101"
    )
    first, second = await asyncio.gather(session.command(msg), session.command(msg))
    assert first == second
    with pytest.raises(ValueError):
        await session.command(dict(msg, id="client102"))
    with pytest.raises(ValueError):
        await session.command(dict(msg, seed=2))
    task = session.task
    await session.command(dict(action="stop", id="client103", epoch=1))
    await asyncio.wait_for(task, 2)
    assert device.opens == device.closes == 1
    assert session.stage == "idle" and not session.events and not session.commands


@pytest.mark.asyncio
async def test_latest_wins_and_old_packet_does_not_survive_reset():
    session = Session(Empty())
    viewer = Viewer()
    session.viewers.add(viewer)
    session.restart({"mode": "observe", "seed": 46}, "start")
    session.stage = "live"
    await session.command(dict(action="prompt", id="client101", epoch=1, text="old"))
    await session.command(dict(action="prompt", id="client102", epoch=1, text="new"))
    assert (
        session.pending["text"] == "new" and session.events[1]["status"] == "replaced"
    )
    viewer.set_frame(b"stale")
    session.frames.append(b"stale")
    session.restart({"mode": "observe", "seed": 46}, "restart")
    assert not session.frames and not viewer.frame
    with pytest.raises(ValueError):
        await session.command(
            dict(action="prompt", id="client103", epoch=1, text="stale")
        )
    session.deadline = 1
    assert "自动释放" in await session.guard()


def test_page_has_no_external_assets():
    page = (Path(__file__).resolve().parents[1] / "demo/compare/index.html").read_text()
    assert "https://" not in page and 'src="http://' not in page
    assert "实测静帧" in page
    assert page.count("data:image/jpeg;base64,") == 10


def test_pin_decisions_are_synchronized_to_the_last_frame_without_residual(monkeypatch):
    class FakePicker:
        def __init__(self, engine, clip, old, new):
            self.count = 0
            self.matched = 0
            self.wanted = True
            self.best = None
            self.score = 0.32
            self.gap = 0.10
            self.applied = None

        def inspect(self, jpeg, end):
            assert self.wanted and jpeg == b"\x02"
            self.count += 1
            if self.count in (2, 4):
                self.matched += 1
                self.best = end
            if self.count == 5:
                self.wanted = False
                self.applied = end + 1

        def status(self):
            return dict(
                count=self.count,
                limit=5,
                matched=self.matched,
                guess="电车",
                best=self.best,
                changed=not self.wanted,
                done=not self.wanted,
                applied=self.applied,
            )

    monkeypatch.setattr(worker, "picker", FakePicker)
    monkeypatch.setattr(worker, "Guidance", lambda seed: SimpleNamespace(row=None))
    monkeypatch.setattr(
        encoding, "native_jpeg", lambda values: [bytes([v]) for v in values]
    )
    monkeypatch.setattr(worker.JointGuidance, "costs", lambda self: [44, 45])
    engine = DummyEngine()
    clip = SimpleNamespace(vote=lambda *args: 0)
    pair = worker.Pair(engine, clip)

    def go(key, rev, epoch=1, mode="pin"):
        return pair.step(
            dict(
                epoch=epoch,
                seed=46,
                mode=mode,
                text=PROMPTS[key],
                revision=rev,
                buffer=14,
            )
        )[0]

    assert go(1, 1)["pin_before"] is None
    blocks = [go(9, 2) for _ in range(6)]
    assert [b["pin_before"]["count"] for b in blocks] == [0, 1, 2, 3, 4, 5]
    assert [b["pin_after"]["count"] for b in blocks] == [1, 2, 3, 4, 5, 5]
    assert not blocks[4]["pin_before"]["changed"]
    assert blocks[4]["pin_after"]["applied"] == 70
    assert blocks[4]["pin_after"]["best"] == 57
    assert all(b["totals"] == [0, 0] for b in blocks)
    assert all(s is None for s in engine.calls)
    assert go(8, 3)["pin_before"]["previous"] == 57
    newer = go(2, 4)
    assert newer["pin_before"]["count"] == 0
    assert newer["pin_before"]["previous"] == 57
    assert go(1, 5, 2, "pinclip")["pin_after"] is None
    a = go(9, 6, 2, "pinclip")
    assert (
        a["left_after"]["pending"]
        and a["after"]["pending"]
        and a["pin_after"]["count"] == 1
    )
    b = go(9, 6, 2, "pinclip")
    assert b["at"] == [22, 22] and b["cost"] == [44, 45]
    assert b["pin_before"]["previous"] == 9
    assert b["pin_after"]["count"] == 2
    assert engine.calls[-1] == (0, 1)


def test_new_defaults_keep_legacy_modes_and_forbid_offline_autostart():
    from demo.compare.session import LEASE
    from longlive.consistency.policy import MODES

    root = Path(__file__).resolve().parents[1]
    assert LEASE == 600
    assert set(MODES) == {"pin", "pinclip", "direct", "observe", "both"}
    html = (root / "demo/compare/index.html").read_text()
    assert "127.0.0.1:18787" in html and "127.0.0.1:18786" not in html
    assert html.index('option value="pin"') < html.index('option value="observe"')
    assert "10 分钟无操作" in html
    assert "已经播过的帧不会被改写" in html


def test_wait_another_round_only_after_a_miss_and_stop_after_three(monkeypatch):
    class Miss:
        def __init__(self, engine, clip, old, new):
            self.applied, self.count, self.matched = None, 0, 0
            self.wanted = True
            self.clip = clip
            self.score = self.gap = 0

        def inspect(self, photo, end):
            self.count += 1
            self.clip.evaluations += 1
            self.wanted = self.count < 5

        def status(self):
            return dict(
                count=self.count,
                limit=5,
                matched=0,
                guess="小丑鱼",
                changed=False,
                best=None,
                applied=None,
                done=not self.wanted,
            )

    monkeypatch.setattr(worker, "picker", Miss)
    monkeypatch.setattr(worker, "Guidance", lambda seed: SimpleNamespace(row=None))
    monkeypatch.setattr(encoding, "native_jpeg", lambda frames: [b"x"] * len(frames))
    pair = worker.Pair(DummyEngine(), SimpleNamespace(evaluations=1))

    def step(text, rev):
        command = dict(text=text, revision=rev, epoch=1, mode="pin", buffer=18, seed=46)
        return pair.step(command)[0]["pin_after"]

    assert step("a", 1) is None
    results = [step("b", 2) for _ in range(18)]
    assert [r["round"] for r in results] == [1] * 5 + [2] * 5 + [3] * 8
    assert [i for i, r in enumerate(results, 1) if r["retrying"]] == [5, 10]
    assert len(results[5]["observations"]) == 1
    assert results[-1]["evaluations"] == results[-1]["selection_checks"] == 15
    assert results[-1]["correction_checks"] == 0
    assert step("c", 3)["round"] == 1
    assert step("d", 4)["evaluations"] == 1
