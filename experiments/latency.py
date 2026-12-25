"""Paired speed/overhead measurements at 512 × 288, with no playout clock."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median
from time import perf_counter

from longlive.consistency.control import create_stream, generate
from longlive.prompts import PROMPTS

ORDER = ("serial", "batch", "rope", "packed", "plain", "residual", "opening", "both")
SCHEDULE = {0: (1, 4), 9: (9, 8), 22: (5, 0)}
BLOCKS = 33


class TimedObserver:
    def __init__(self, observer):
        self.inner = observer
        self.ms = []

    @property
    def evaluations(self):
        return self.inner.evaluations

    def scores(self, jpeg, texts):
        before = self.evaluations
        start = perf_counter()
        result = self.inner.scores(jpeg, texts)
        if before != self.evaluations:
            self.ms.append(round(1000 * (perf_counter() - start), 4))
        return result

    def vote(self, jpeg, texts):
        values = self.scores(jpeg, texts)
        return values.index(max(values))


def run(pool, observer, name, warmup=False):
    import torch
    from longlive.inference.rotation import rotate

    pool.kernel.fused = rotate if name not in ("serial", "batch") else None
    pool.kernel.normalize = name in ("plain", "residual", "opening", "both")
    pool.packed = pool.kernel.normalize or name == "packed"
    mode = name if name in ("residual", "opening", "both") else "plain"
    groups = [[1], [2]] if name == "serial" else [[1, 2]]
    log, hashes = [], {}
    torch.cuda.synchronize()
    torch.cuda.reset_peak_memory_stats()
    for ids in groups:
        streams = [create_stream(i, 41 + i, mode) for i in ids]
        for j in range(6 if warmup else BLOCKS):
            if j in SCHEDULE:
                prompts = {i: PROMPTS[SCHEDULE[j][i - 1]] for i in ids}
            observer.ms.clear()
            start = perf_counter()
            frames, packets, part = generate(pool, observer, streams, prompts, 36)
            torch.cuda.synchronize()
            elapsed = round(1000 * (perf_counter() - start), 3)
            part.update(wall_ms=elapsed, clip_ms=observer.ms.copy(), step=j, rows=ids)
            log.append(part)
            for i in ids:
                hashes[f"{j}-{i}"] = sha256(frames[i]).hexdigest()
            del frames, packets
        for i in ids:
            assert pool.reset(i)
    total = sum(x["wall_ms"] for x in log)
    result = dict(
        name=name,
        total=total,
        allocated=torch.cuda.max_memory_allocated() / 2**20,
        fps=(BLOCKS * 12 - 3) * 2 * 1000 / total,
        log=log,
        hashes=hashes,
        # Timings for paired ordinary blocks, excluding initial fill & both refreshes.
        regular=median(
            sum(x["wall_ms"] for x in log if x["step"] == j)
            for j in range(5, BLOCKS)
            if j not in SCHEDULE
        ),
    )
    print("complete", name, round(total), round(result["regular"], 2), flush=True)
    return result


def main():
    from longlive.inference.engine import Engine
    from longlive.consistency.observer import Observer, warm_observer

    parser = argparse.ArgumentParser()
    parser.add_argument("--clip", type=Path, required=True)
    args = parser.parse_args()
    folder = Path(os.environ["BENCH_DIR"]) / os.environ["BENCH_LABEL"]
    folder.mkdir()
    observer = TimedObserver(Observer(args.clip))
    warm_observer(observer, 512, 288)
    pool = Engine(2, 512, 288, release_text=True)
    try:
        for n in ("serial", "batch", "rope", "plain"):
            run(pool, observer, n, warmup=True)
        for repeat, ordering in enumerate((ORDER, reversed(ORDER))):
            for name in ordering:
                result = run(pool, observer, name)
                (folder / f"{repeat}-{name}.json").write_text(json.dumps(result))
    finally:
        pool.close()


if __name__ == "__main__":
    main()
