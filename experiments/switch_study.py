"""Matched LongLive switches for the private experiment. Run under guard.py.

No live sessions, network ports or user text. Each starting scene uses a triplet of rows.
A shared clock releases simultaneous
JPEGs to a local sink. It measures availability for playout on this machine,
not browser receipt or the throughput of any one policy in isolation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import queue
from threading import Thread
import time

from longlive.consistency.policy import Check, candidates
from longlive.prompts import PROMPTS
from longlive.inference.request import Request

SEEDS = tuple(range(42, 50))
FROM = (4, 1)
TARGET = 8
SWITCH_BLOCK = 7
COMMAND_FRAME = 64
BLOCKS = 17
FPS = 20
NAMES = ("plain", "immediate", "checked")
now = time.monotonic


def frame_start(block):
    return 1 if not block else 12 * block - 2


def requests(seed: int, block: int, origins=FROM):
    changed = block >= SWITCH_BLOCK
    return [
        Request(
            i + 1, seed, TARGET if changed else origins[i // 3], block * 3, int(changed)
        )
        for i in range(3 * len(origins))
    ]


def picked(rows, offset):
    """One image already on screen at the stated deadline, never a future frame."""
    return max(row["seq"] for row in rows if row["seconds"] <= offset)


class Player:
    def __init__(self):
        self.frames = queue.Queue(maxsize=48)
        self.receipts = []
        self.thread = Thread(target=self.play, daemon=True)

    def play(self):
        due = now()
        while True:
            item = self.frames.get(timeout=20)
            if item is None:
                break
            seq, jpgs = item
            time.sleep(max(0, due - now()))
            stamp = now()
            self.receipts.append((seq, stamp, jpgs))
            due = max(due, stamp - 0.005) + 1 / FPS

    def wait_for(self, n):
        deadline = now() + 15
        while len(self.receipts) < n:
            if now() > deadline or not self.thread.is_alive():
                raise TimeoutError("no playout")
            time.sleep(0.001)


def trial(engine, observer, seed, root, origins, count):
    import numpy as np
    from longlive.consistency.guidance import Guidance
    from longlive.inference.encoding import native_jpeg

    sessions = tuple(range(1, 3 * len(origins) + 1))
    guide = Guidance(seed, sessions)
    judge = [candidates(PROMPTS[p], PROMPTS[TARGET]) for p in origins]
    gates = [Check(test[-1]) for test in judge]
    player = Player()
    records = []
    activated = {}
    cue = None
    emitted = 0
    path = root / str(seed)
    path.mkdir()
    for k in range(count):
        if k == 3:
            player.thread.start()
        # Bound pre-roll and issue the change after the same frame for all runs.
        if k == SWITCH_BLOCK:
            player.wait_for(COMMAND_FRAME)
            cue = now()
            assert len(player.receipts) == COMMAND_FRAME
        elif k >= 3:
            player.wait_for(emitted - 18)
        buffer = emitted - len(player.receipts)
        rows = []
        if k == SWITCH_BLOCK:
            rows = [3 * i + 1 for i in range(len(origins))]
        elif k > SWITCH_BLOCK:
            rows = [3 * i + 2 for i, check in enumerate(gates) if check.begin(buffer)]
        for r in rows:
            assert r not in activated and r % 3 != 0
            activated[r] = frame_start(k)

        def correct(pool, items, states, latents):
            import torch

            result = torch.zeros_like(latents, dtype=torch.float32)
            for row in rows:
                guide.row = row
                delta = guide(pool, items, states, latents)
                result[row].copy_(delta[row])
            return result

        t = now()
        frames, stages, swaps = engine.generate(
            requests(seed, k, origins), correction=correct if rows else None
        )
        elapsed = now() - t
        assert not swaps and list(frames) == list(sessions)
        assert frame_start(k) == emitted + 1
        # Equality before any intervention is an experimental requirement.
        for row in range(len(sessions)):
            if row % 3 and row not in activated:
                assert np.array_equal(frames[row + 1], frames[row // 3 * 3 + 1])
        hashes = [hashlib.sha256(frames[n].tobytes()).hexdigest() for n in sessions]
        batch = [native_jpeg(frames[n]) for n in sessions]
        for paired in zip(*batch, strict=True):
            emitted += 1
            player.frames.put((emitted, paired), timeout=10)
        votes = []
        if k >= SWITCH_BLOCK:
            for i, check in enumerate(gates):
                if check.wanted:
                    a = now()
                    names, captions, target = judge[i]
                    guess = observer.vote(batch[3 * i + 2][-1], captions)
                    check.see(guess)
                    votes.append(
                        dict(
                            row=3 * i + 2,
                            predicted=names[guess],
                            match=guess == target,
                            sec=now() - cue,
                            cost=now() - a,
                        )
                    )
        records.append(
            dict(
                block=k,
                start=t,
                compute=elapsed,
                stages=stages,
                corrected=rows,
                buffer=buffer,
                votes=votes,
                hashes=hashes,
            )
        )
    player.frames.put(None, timeout=5)
    player.thread.join(12)
    assert len(player.receipts) == emitted == frame_start(count) - 1
    assert not player.thread.is_alive()
    timeline = []
    with (path / "video.dat").open("xb") as stream:
        for j, (seq, stamp, jpgs) in enumerate(player.receipts, start=1):
            assert j == seq
            sizes = [len(jpg) for jpg in jpgs]
            timeline.append(
                dict(seq=seq, seconds=stamp - cue, offset=stream.tell(), sizes=sizes)
            )
            stream.write(b"".join(jpgs))
    for entry in records:
        entry["start"] -= cue
    assert timeline[-1]["seconds"] > 5.5
    for s in sessions:
        assert engine.reset(s)
    result = dict(
        seed=seed,
        blocks=records,
        frames=timeline,
        first=frame_start(SWITCH_BLOCK),
        activated=activated,
        rows=NAMES,
        sources=origins,
        target=TARGET,
        fps=FPS,
        no_history_carried=not engine.slots,
        command_after=COMMAND_FRAME,
    )
    assert result["no_history_carried"]
    (path / "run.json").write_text(json.dumps(result, ensure_ascii=False))
    print(
        "matched",
        origins,
        seed,
        "first",
        round(timeline[result["first"] - 1]["seconds"], 3),
        "actions",
        activated,
        "duration",
        round(timeline[-1]["seconds"], 3),
        flush=True,
    )


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--clip", type=Path, required=True)
    args.add_argument(
        "--combined",
        action="store_true",
        help="both triplets at once to measure low-buffer deferrals",
    )
    opts = args.parse_args()
    from longlive.consistency.observer import Observer
    from longlive.inference.engine import Engine
    import io
    from PIL import Image

    root = Path(os.environ["BENCH_DIR"]) / os.environ["BENCH_LABEL"]
    root.mkdir()
    observer = Observer(opts.clip)
    buf = io.BytesIO()
    Image.new("RGB", (384, 224)).save(buf, "JPEG")
    observer.vote(buf.getvalue(), candidates(PROMPTS[4], PROMPTS[8])[1])
    engine = Engine(6 if opts.combined else 3, 384, 224, packed=True, release_text=True)
    try:
        for origins in [FROM] if opts.combined else [(4,), (1,)]:
            group = root if opts.combined else root / str(origins[0])
            group.mkdir(exist_ok=True)
            for seed in SEEDS:
                trial(
                    engine,
                    observer,
                    seed,
                    group,
                    origins,
                    BLOCKS if opts.combined else 15,
                )
    finally:
        engine.close()
    print("study complete", flush=True)


if __name__ == "__main__":
    main()
