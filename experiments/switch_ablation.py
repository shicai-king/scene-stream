"""Matched one-minute streams. Run only via guard.py with synthetic prompts."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
from time import perf_counter

from longlive.consistency.control import MODES, create_stream, generate
from longlive.prompts import PROMPTS

CUES = {0: 1, 17: 9, 42: 5, 67: 0, 84: 8}
FPS, FRAMES = 20, 1200


def resident_mib():
    rss = Path("/proc/self/status").read_text().split("VmRSS:", 1)[1]
    return int(rss.split()[0]) / 1024


def trial(engine, observer, path, seed):
    import numpy as np
    import torch

    path.mkdir()
    logs, last = [], {}
    source = None
    streams = [create_stream(i, seed, policy) for i, policy in enumerate(MODES, 1)]
    with ExitStack() as stack:
        files = (
            {
                s.session: stack.enter_context((path / (s.mode + ".mjpg")).open("xb"))
                for s in streams
            }
            if seed == 42
            else {}
        )
        for step in range(101):
            source = CUES.get(step, source)
            prompts = {s.session: PROMPTS[source] for s in streams}
            # Unpaced comparison. Permit corrections without simulating network stalls.
            frames, packets, log = generate(engine, observer, streams, prompts, 36)
            if step < 17:
                assert all(np.array_equal(frames[1], f) for f in frames.values())
            end = streams[0].frames
            log.update(step=step, source=source, end=end)
            log["raw_sha256"] = [sha256(frames[i]).hexdigest() for i in range(1, 5)]
            for s in streams:
                i = s.session
                keep = len(packets[i]) - max(0, end - FRAMES)
                if files:
                    files[i].writelines(packets[i][:keep])
                if step >= 17 and end <= FRAMES:
                    (path / f"{i}-{end}.jpg").write_bytes(packets[i][-1])
                # A pixel-change diagnostic, not a judgement of picture quality.
                rgb = frames[i][:keep, ::4, ::4].astype(np.int16)
                block = np.concatenate([last[i], rgb]) if i in last else rgb
                log["decisions"][i]["change"] = round(
                    float(np.abs(np.diff(block, axis=0)).mean()), 5
                )
                last[i] = rgb[-1:]
            logs.append(log)
            if step % 25 == 0:
                print("seed", seed, "block", step, "time", round(log["total_ms"]))
    assert end == 1209
    torch.cuda.synchronize()
    for s in streams:
        assert engine.reset(s.session)
    (path / "run.json").write_text(
        json.dumps(
            dict(
                width=engine.width,
                height=engine.height,
                seed=seed,
                arms=MODES,
                schedule=CUES,
                fps=FPS,
                frames=FRAMES,
                blocks=logs,
            )
        )
    )
    print("finished", seed, flush=True)


def main():
    from longlive.inference.engine import Engine
    from longlive.consistency.observer import Observer, warm_observer

    parser = argparse.ArgumentParser()
    parser.add_argument("--clip", type=Path, required=True)
    parser.add_argument("--seeds", type=int, nargs="+", default=list(range(42, 50)))
    parser.add_argument("--width", type=int, default=512)
    parser.add_argument("--height", type=int, default=288)
    args = parser.parse_args()
    folder = Path(os.environ["BENCH_DIR"]) / os.environ["BENCH_LABEL"]
    folder.mkdir()
    start, rss = perf_counter(), resident_mib()
    observer = Observer(args.clip)
    warm_observer(observer, args.width, args.height)
    info = dict(
        load_seconds=round(perf_counter() - start, 3),
        params=sum(p.numel() for p in observer.model.parameters()),
        cpu_mib=sum(p.numel() * p.element_size() for p in observer.model.parameters())
        / 2**20,
        rss_increase_mib=resident_mib() - rss,
        devices=sorted({str(p.device) for p in observer.model.parameters()}),
    )
    print("observer", info)
    (folder / "observer.json").write_text(json.dumps(info))
    engine = Engine(
        4,
        args.width,
        args.height,
        packed=True,
        release_text=True,
        fused=True,
        normalize=True,
    )
    try:
        for seed in args.seeds:
            trial(engine, observer, folder / str(seed), seed)
    finally:
        engine.close()


if __name__ == "__main__":
    main()
