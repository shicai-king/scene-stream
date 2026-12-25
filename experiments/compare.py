"""Time the original and fused expressions on the same model in one process.

This is an unpaced compute comparison, intentionally independent of the
JPEG receiver. Frames are compared on CPU and immediately discarded.
"""

import argparse
import gc
import json
import time
from statistics import median

import numpy as np
import torch

from longlive.inference.request import Request
from longlive.inference.engine import Engine
from longlive.inference.rotation import rotate
from longlive.inference.scope_model import stats, sync, D, DT


def numeric(pool):
    """Check the fused operator first, including distinct temporal offsets."""
    results = []
    for b, starts in [(1, (0,)), (2, (12, 21)), (2, (300, 501))]:
        q, k = torch.randn(2, b, 1008, 12, 128, device=D, dtype=DT).unbind()
        phase = pool.kernel.phase(3, 14, 24, pool.gen.model.freqs.to(D), starts)

        def original(x):
            c = torch.view_as_complex(x.double().reshape(b, 1008, 12, 64, 2))
            return torch.view_as_real(c * phase).flatten(3).to(DT)

        diffs = [
            int(torch.count_nonzero(original(x) != y)) for x, y in zip([q, k], rotate(q, k, phase))
        ]
        results.append(dict(positions=starts, mismatches=diffs, n=q.numel() * 2))
    print("numeric", json.dumps(results), flush=True)
    return results


def run(pool, size, count, mode, baseline):
    fused = mode != "original"
    assert not pool.slots and not pool.last
    pool.graphs.clear()
    gc.collect()
    torch.cuda.empty_cache()
    torch.cuda.reset_peak_memory_stats()
    pool.kernel.fused = rotate if fused else None
    pool.kernel.normalize = mode == "normalized"
    pool.packed = mode in {"packed", "normalized"}
    measurements = []
    identical = 0
    error = 0.0
    pixels = 0
    diffs = []
    for i in range(count):
        reqs = [
            Request(r, 42 + r, 7 + r % 3 if 10 <= i < 16 and r < 5 else r % 6, 3 * i)
            for r in range(size)
        ]
        start = time.monotonic()
        frames, stages, _ = pool.generate(reqs)
        end = time.monotonic()
        ms = (end - start) * 1000
        if i >= 5 and i not in (10, 16):
            measurements.append(dict(ms=ms, **stages))
        for k, a in frames.items():
            if not fused:
                baseline[i, k] = a
            else:
                y = baseline[i, k]
                n = len(y)
                pixels += y.size
                if np.array_equal(a, y):
                    identical += n
                    continue
                delta = np.abs(a.astype(np.int16) - y)
                identical += int((delta.max(axis=(1, 2, 3)) == 0).sum())
                error += float(delta.sum())
                diffs.append((i, k, float(delta.mean()), int(delta.max())))
        print("compute", mode, i, round(ms, 2), flush=True)
    mem = stats()
    for r in range(size):
        assert pool.reset(r)
    sync()
    result = dict(
        fused=fused,
        mode=mode,
        n=len(measurements),
        median={k: round(median(m[k] for m in measurements), 3) for k in measurements[0]},
        raw=[round(m["ms"], 3) for m in measurements],
        mem=mem,
    )
    if fused:
        result.update(
            identical=identical,
            total=size * (count * 12 - 3),
            mae=error / pixels,
            first_diffs=diffs[:3],
            max_block_error=max((v[2] for v in diffs), default=0),
        )
    return result


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--rooms", type=int, default=8, choices=(2, 6, 8))
    p.add_argument("--count", type=int, default=24, choices=range(18, 41))
    p.add_argument("--extended", action="store_true")
    a = p.parse_args()
    pool = Engine(a.rooms, 384, 224, graph_sizes=(a.rooms,))
    try:
        expr = numeric(pool)
        ref = {}
        modes = ["original", "rotary"]
        if a.extended:
            modes += ["packed", "normalized"]
        pair = []
        for mode in modes:
            item = run(pool, a.rooms, a.count, mode, ref)
            pair.append(item)
            print("variant", json.dumps(item), flush=True)
        ref.clear()
        print(
            "comparison",
            json.dumps(dict(rooms=a.rooms, count=a.count, numeric=expr, variants=pair)),
            flush=True,
        )
    finally:
        pool.close()


if __name__ == "__main__":
    main()
