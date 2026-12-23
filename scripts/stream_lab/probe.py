"""GPU invariance tests. Only generated digests and aggregate errors leave memory."""

import hashlib
import json
import time
import numpy as np
from engine import Engine
from scripts.stream_lab.requests_lab import Request
from scope_model import stats


def run(pool, *, neighbor=4, reverse=False):
    source, other, new = (1, 2, 3)
    pos = {source: 0, other: 0, new: 0}
    output = {source: [], other: [], new: []}
    swaps = 0

    def step(keys):
        nonlocal swaps
        if reverse:
            keys = keys[::-1]
        ids = {
            source: 1 if pos[source] < 24 else 8,
            other: neighbor,
            new: 2 if pos[new] < 15 else 9,
        }
        reqs = [Request(k, 41 + k, ids[k], pos[k]) for k in keys]
        rgb, stages, n = pool.generate(reqs)
        swaps += n
        for k in keys:
            pos[k] += 3
            output[k].append(rgb[k])
        print("step", keys, list(pos.values()), round(sum(stages.values()), 2), flush=True)

    for _ in range(5):
        step([source, other])
    step([other])
    assert pool.reset(other)
    assert not pool.reset(other)
    # Replacement occupies the wiped physical row. Its first four blocks
    # must not see any data from the closed stream.
    for _ in range(4):
        step([new])
    for _ in range(5):
        step([source, new])
    assert pool.reset(new)
    assert pool.reset(source)
    assert not pool.slots
    return output, swaps


def main():
    pool = Engine(2, 384, 224, graph_sizes=(1, 2))
    try:
        start = time.monotonic()
        a, swaps = run(pool)
        b, _ = run(pool, neighbor=5)
        c, _ = run(pool, reverse=True)

        def summarize(x, y, k):
            return dict(
                equal=sum(np.array_equal(i, j) for i, j in zip(x[k], y[k], strict=True)),
                total=len(x[k]),
                mae=round(
                    float(
                        np.mean(
                            [
                                np.abs(i.astype(np.int16) - j).mean()
                                for i, j in zip(x[k], y[k], strict=True)
                            ]
                        )
                    ),
                    5,
                ),
            )

        def digest(block):
            return hashlib.sha256(block.tobytes()).hexdigest()[:16]

        result = dict(
            changed_neighbor=[summarize(a, b, k) for k in (1, 2, 3)],
            reversed=[summarize(a, c, k) for k in (1, 2, 3)],
            swaps=swaps,
            first=[digest(a[k][0]) for k in (1, 2, 3)],
            replays={k: v.n for k, v in pool.graphs.items()},
            memory=stats(),
            time=round(time.monotonic() - start, 3),
        )
        print("proof", json.dumps(result), flush=True)
        assert all(
            result["changed_neighbor"][k]["equal"] == result["changed_neighbor"][k]["total"]
            for k in (0, 2)
        )
        assert (
            result["changed_neighbor"][1]["mae"] > 1 and swaps and all(result["replays"].values())
        )
    finally:
        pool.close()


if __name__ == "__main__":
    main()
