"""GPU invariance tests. Only generated digests and aggregate errors leave memory."""

import argparse
import hashlib
import json
import time
import numpy as np
from longlive.inference.engine import Engine
from longlive.inference.request import Request
from longlive.inference.encoding import compress, native_jpeg
from longlive.inference.scope_model import stats


def run(pool, *, neighbor=4, reverse=False, prefetch=False):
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
        if prefetch:
            for req in reqs:
                if (req.session, req.position) in ((source, 24), (new, 15)):
                    assert pool.prefetch([req]) == 1
                elif (req.session, req.position) in ((source, 21), (new, 12)):
                    # Deliberately complete a stale instruction first.
                    assert pool.prefetch([Request(req.session, req.seed, 3, req.position, 99)]) == 1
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--fused", action="store_true")
    opt = parser.parse_args().fused
    pool = Engine(2, 384, 224, graph_sizes=(1, 2), fused=opt, normalize=opt, packed=opt)
    try:
        start = time.monotonic()
        a, swaps = run(pool)
        b, _ = run(pool, neighbor=5)
        c, _ = run(pool, reverse=True)
        d, _ = run(pool, prefetch=True)
        pool.release_text = True
        e, _ = run(pool)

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

        total = equal = 0
        for blocks in a.values():
            for block in blocks:
                baseline, native = compress(block), native_jpeg(block)
                total += len(baseline)
                equal += sum(u == v for u, v in zip(baseline, native, strict=True))
        assert total == equal > 0

        result = dict(
            jpeg=dict(total=total, equal=equal),
            changed_neighbor=[summarize(a, b, k) for k in (1, 2, 3)],
            reversed=[summarize(a, c, k) for k in (1, 2, 3)],
            prefetched=[summarize(a, d, k) for k in (1, 2, 3)],
            released_text=[summarize(a, e, k) for k in (1, 2, 3)],
            early_releases=pool.early_releases,
            used=pool.consumed,
            discarded=pool.discarded,
            swaps=swaps,
            first=[digest(a[k][0]) for k in (1, 2, 3)],
            replays={k: v.n for k, v in pool.graphs.items()},
            memory=stats(),
            time=round(time.monotonic() - start, 3),
        )
        print("proof", json.dumps(result), flush=True)
        assert pool.consumed == 2 and pool.discarded == 2 and pool.early_releases > 0
        assert all(
            t["equal"] == t["total"]
            for name in ("prefetched", "reversed", "released_text")
            for t in result[name]
        )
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
