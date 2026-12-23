"""CPU-only check of JPEG scaling on the synthetic --sample capture.

Use an isolated Scope environment with CUDA_VISIBLE_DEVICES='' for this.
Never include raw content or use an external image source for the check.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from statistics import median
import time

import numpy as np
from PIL import Image

from scripts.stream_lab.benchmark import compress, native_jpeg


def check(frames, repeats=10):
    old = compress(frames)
    new = native_jpeg(frames)
    equal = sum(a == b for a, b in zip(old, new, strict=True))
    assert len(old) == len(frames) == equal
    variants = []
    for codec in (compress, native_jpeg):
        for threads in (1, 4, 8):
            elapsed = []
            with ThreadPoolExecutor(max_workers=threads) as workers:
                for i in range(1 + repeats):
                    start = time.perf_counter()
                    outputs = list(workers.map(codec, [frames] * 8))
                    dt = (time.perf_counter() - start) * 1000
                    assert all(out == old for out in outputs)
                    if i:
                        elapsed.append(round(dt, 3))
            variants.append(
                dict(codec=codec.__name__, threads=threads, ms=elapsed, median=median(elapsed))
            )
    return dict(equal=equal, total=len(frames), copies=8, variants=variants)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    directory = parser.parse_args().folder
    images = []
    for path in sorted(directory.glob("*.jpg")):
        with Image.open(path) as picture:
            assert picture.size == (384, 224) and picture.mode == "RGB"
            images.append(np.asarray(picture))
    assert len(images) == 11
    # Add one repeat to reach the same 12-frame block size as playback.
    frames = np.stack(images + images[:1])
    frames.setflags(write=False)
    print(json.dumps(check(frames)))


if __name__ == "__main__":
    main()
