"""Test whether prompt-switch failures depend on the retained opening.

First run: isolate the opening, previous block and a one-round selection.
Follow-up: compare delayed selection and temporary hiding of the opening.
No live sessions, real prompt text or user images.
"""

from __future__ import annotations

from pathlib import Path
import hashlib
import json
import os
import time
import argparse

from longlive.consistency.anchor import AnchorPicker
from longlive.prompts import PROMPTS

from longlive.inference.request import Request
from experiments.switch_study import SEEDS, SWITCH_BLOCK, frame_start

POST_BLOCKS = 24
POLICIES = ("normal", "no_opening", "late_hide", "no_opening_or_previous", "replace")


RETRY_POLICIES = ("normal", "replace", "retry", "hide_and_replace", "hide_on_miss")


def retry_cuts(age, applied):
    """Silence old keys until a new opening is available on two test rows."""
    return (
        0,
        0,
        0,
        3 if age >= 0 and 3 not in applied else 0,
        3 if age >= 5 and 4 not in applied else 0,
    )


def cuts(age: int, recache: bool):
    """Leading latent time positions to omit for each row, after a switch."""
    if age < 0:
        return (0, 0, 0, 0)
    # A refresh writes the last six positions. Do not drop any of these.
    # During the first actual generation call only the last three are new.
    return (0, 3, 3 if age >= 2 else 0, 6 if age == 0 and not recache else 3)


class Reader:
    def __init__(self, attend, span, torch):
        self.attend = attend
        self.span = span
        self.torch = torch
        self.age = -1
        self.calls = 0
        self.retry = False
        self.applied = set()

    def __call__(self, q, k, v):
        if self.age < 0 or q.shape[0] == 1:
            return self.attend(q, k, v)
        assert k.shape == v.shape and k.shape[:2] == (len(POLICIES), 9 * self.span)
        assert q.shape[1] in (3 * self.span, 6 * self.span)
        rows = []
        # Use the same batch size and execution path for every comparison.
        policy = (
            retry_cuts(self.age, self.applied)
            if self.retry
            else (*cuts(self.age, q.shape[1] == 6 * self.span), 0)
        )
        for i, skip in enumerate(policy):
            s = skip * self.span
            rows.append(self.attend(q[i : i + 1], k[i : i + 1, s:], v[i : i + 1, s:]))
        self.calls += 1
        return self.torch.cat(rows)


def trial(pool, reader, seed, path, clip):
    import numpy as np
    from longlive.inference.encoding import native_jpeg

    path.mkdir()
    groups = []
    reader.age = -1
    reader.applied.clear()
    pinned = None
    pickers = {}
    attempts = {1: 1, 2: 3, 3: 3, 4: 3} if reader.retry else {4: 1}
    scans = {i: [] for i in attempts}
    rows = list(range(1, len(POLICIES) + 1))
    with (path / "video.dat").open("xb") as stream:
        for j in range(SWITCH_BLOCK + POST_BLOCKS):
            age = reader.age = j - SWITCH_BLOCK
            reader.calls = 0
            inputs = [
                Request(i + 1, seed, 1 if age < 0 else 9, j * 3, int(age >= 0))
                for i in range(len(POLICIES))
            ]
            if age >= 0 and age % AnchorPicker.limit == 0:
                for i, count in attempts.items():
                    if i not in reader.applied and age < count * AnchorPicker.limit:
                        pickers[i] = AnchorPicker(
                            pool, i + 1, clip, PROMPTS[1], PROMPTS[9]
                        )
            if age == 0:
                pinned = [
                    layer[key][:, : 3 * pool.span].clone()
                    for layer in pool.kv
                    for key in ("k", "v")
                ]
            frames, timing, swaps = pool.generate(inputs)
            assert not swaps and list(frames) == rows
            if age < 0:
                assert all(np.array_equal(frames[1], frames[m]) for m in rows[1:])
            if reader.retry:
                if 1 not in reader.applied:
                    assert np.array_equal(frames[1], frames[2])
                if 2 not in reader.applied:
                    assert np.array_equal(frames[1], frames[3])
                if age < 5 or 1 in reader.applied:
                    assert all(np.array_equal(frames[2], frames[m]) for m in (3, 5))
            else:
                if 4 not in reader.applied:
                    assert np.array_equal(frames[1], frames[5])
                if age in (0, 1):
                    assert np.array_equal(frames[1], frames[3])
            if age >= 0:
                assert reader.calls == len(pool.kv) * (4 if age == 0 else 3)
            # Save a deterministic sample at 5 Hz, plus the last pre-switch frame.
            sizes = []
            start = stream.tell()
            positions = [len(frames[1]) - 1] if age < 0 else [3, 7, 11]
            for row in rows:
                pictures = native_jpeg(frames[row][positions])
                sizes.append([len(p) for p in pictures])
                for picture in pictures:
                    stream.write(picture)
                i = row - 1
                picker = pickers.get(i)
                if picker and picker.wanted:
                    before = time.perf_counter()
                    end = frame_start(j) + positions[-1]
                    picker.inspect(pictures[-1], end)
                    reader.torch.cuda.synchronize()
                    scans[i].append(
                        dict(
                            end=end,
                            score=picker.score,
                            gap=picker.gap,
                            **picker.status(),
                            ms=round(1000 * (time.perf_counter() - before), 3),
                        )
                    )
                    if picker.applied:
                        reader.applied.add(i)
            groups.append(
                dict(
                    block=j,
                    age=age,
                    sizes=sizes,
                    offset=start,
                    index=[frame_start(j) + n for n in positions],
                    calls=reader.calls,
                    ms=round(sum(timing.values()), 2),
                    hashes=[
                        hashlib.sha256(f.tobytes()).hexdigest() for f in frames.values()
                    ],
                )
            )
        final = [
            layer[key][:, : 3 * pool.span] for layer in pool.kv for key in ("k", "v")
        ]
        changed = [
            any(
                not reader.torch.equal(a[i], b[i])
                for a, b in zip(pinned, final, strict=True)
            )
            for i in range(len(POLICIES))
        ]
        assert {i for i, flag in enumerate(changed) if flag} == reader.applied
        for i, count in attempts.items():
            assert len(scans[i]) == min(
                count * AnchorPicker.limit,
                ((pickers[i].applied or 10_000) - frame_start(SWITCH_BLOCK)) // 12,
            )
        del pinned, final
    for i in rows:
        assert pool.reset(i)
    (path / "run.json").write_text(
        json.dumps(
            dict(
                policies=RETRY_POLICIES if reader.retry else POLICIES,
                seed=seed,
                groups=groups,
                source=1,
                target=9,
                opening_unchanged=[not c for c in changed],
                scans=scans[4],
                **(dict(scans_by_row=scans) if reader.retry else {}),
                switch=frame_start(SWITCH_BLOCK),
                played_at_fps=20,
            )
        )
    )
    print(
        "completed seed",
        seed,
        "picker (selected, applied)",
        {i: (p.best, p.applied) for i, p in pickers.items()},
        flush=True,
    )


def main():
    from longlive.inference.engine import Engine
    import torch

    from longlive.consistency.observer import Observer

    parser = argparse.ArgumentParser()
    parser.add_argument("--clip", type=Path, required=True)
    parser.add_argument("--retry", action="store_true")
    args = parser.parse_args()
    clip = Observer(args.clip)
    folder = Path(os.environ["BENCH_DIR"]) / os.environ["BENCH_LABEL"]
    folder.mkdir()
    pool = Engine(len(POLICIES), 384, 224, packed=True, release_text=True)
    reader = Reader(pool.kernel.read_history, pool.span, torch)
    reader.retry = args.retry
    pool.kernel.read_history = reader
    try:
        for seed in SEEDS:
            trial(pool, reader, seed, folder / str(seed), clip)
    finally:
        pool.close()
    print("study complete", flush=True)


if __name__ == "__main__":
    main()
