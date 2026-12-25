"""The demo's single model process. It can only speak to its owner via a socketpair."""

import ctypes
import json
import logging
import os
from pathlib import Path
import signal
import socket
import traceback

from longlive.consistency.control import create_stream, generate
from longlive.prompts import PROMPTS

WIDTH, HEIGHT, RATE, SLOTS = 512, 288, 20, 2


def run(link):
    def emit(kind, **data):
        link.sendall(json.dumps(dict(kind=kind, **data)).encode() + b"\n")

    logging.disable(logging.CRITICAL)
    from longlive.inference import scope_model
    from longlive.inference.engine import Engine
    from longlive.consistency.observer import Observer, warm_observer

    scope_model.emit = lambda *args, **kw: None
    observer = Observer(Path(os.environ["PAIR_CLIP"]))
    warm_observer(observer, WIDTH, HEIGHT)
    engine = Engine(
        SLOTS, WIDTH, HEIGHT, packed=True, release_text=True, fused=True, normalize=True
    )
    streams = {}

    def clean(i):
        if i in streams:
            streams.pop(i)
            if not engine.reset(i):
                raise RuntimeError("slot cleanup failed")
            observer.features = observer.texts = observer._last = None
        if i in engine.slots or i in engine.placement.rows or i in engine.prepared:
            raise RuntimeError("retained a retired session")

    def step(data):
        active, prompts = [], {}
        for item in data["rows"]:
            i, seed = item["id"], item["seed"]
            if item["fresh"]:
                clean(i)
            if i not in streams:
                if len(streams) >= SLOTS or item["pos"]:
                    raise RuntimeError("cannot bind session")
                streams[i] = create_stream(i, seed)
            s = streams[i]
            if (s.pos, s.seed) != (item["pos"], seed):
                raise RuntimeError("unexpected slot state")
            active.append(s)
            prompts[i] = item["text"]
        _, packets, report = generate(
            engine, observer, active, prompts, data["minimum"]
        )
        return packets, report

    # Warm both the single and concurrent kernels. No warmup JPEG or history
    # survives the reset. Do this before exposing the rooms.
    for n in range(1, SLOTS + 1):
        rows = [
            dict(id=i, seed=42 + i, text=PROMPTS[i], fresh=False, pos=0)
            for i in range(1, n + 1)
        ]
        for j in range(6):
            for row in rows:
                row["pos"] = j * 3
                if j == 4:
                    row["text"] = PROMPTS[9]
            step(dict(rows=rows, minimum=20))
        for row in rows:
            clean(row["id"])
    emit("ready")
    reader = link.makefile("rb")
    while raw := reader.readline(65536):
        if not raw.endswith(b"\n"):
            raise ValueError("invalid command size")
        data = json.loads(raw)
        if data["op"] == "release":
            clean(data["id"])
            emit("released", id=data["id"])
        elif data["op"] == "step":
            packets, report = step(data)
            sizes = {i: [len(frame) for frame in part] for i, part in packets.items()}
            emit("video", sizes=sizes, **report)
            for part in packets.values():
                link.sendall(b"".join(part))
            del packets, part, data, raw
        else:
            raise ValueError("unexpected command")


if __name__ == "__main__":
    if ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0):
        raise SystemExit(1)
    if os.getppid() != int(os.environ["PAIR_PARENT"]):
        raise SystemExit(1)
    with socket.socket(fileno=int(os.environ["PAIR_CHANNEL"])) as link:
        try:
            run(link)
        except Exception as exc:
            frames = traceback.extract_tb(exc.__traceback__)
            summary = {
                "kind": "failure",
                "error": type(exc).__name__,
                "stack": [f"{Path(x.filename).name}:{x.lineno}" for x in frames[-12:]],
            }
            try:
                link.sendall(json.dumps(summary).encode() + b"\n")
            except OSError:
                pass
            raise SystemExit(1)
