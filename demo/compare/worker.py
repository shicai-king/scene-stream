"""Single GPU child for the private two-stream viewer. No listening sockets."""

import ctypes
import json
import logging
import os
from pathlib import Path
import signal
import socket
import struct
import traceback

from longlive.consistency.guidance import Guidance
from longlive.consistency.policy import Check, MODES, candidates


class JointGuidance:
    """Two independent rows, each with its own scratch and correction RNG."""

    row = (0, 1)

    def __init__(self, guide):
        self.guide = guide
        self.events = []

    def __call__(self, engine, items, qs, x):
        import torch

        total = None
        for row in self.row:
            first, last = (torch.cuda.Event(enable_timing=True) for _ in range(2))
            first.record()
            self.guide.row = row
            delta = self.guide(engine, items, qs, x)
            last.record()
            self.events.append((first, last))
            if total is None:
                total = delta
            else:
                total.add_(delta)
        return total

    def costs(self):
        # Engine.generate synchronizes at the end of the block.
        return [round(a.elapsed_time(b)) for a, b in self.events]


def picker(engine, clip, old, new):
    from longlive.consistency.anchor import AnchorPicker

    return AnchorPicker(engine, 2, clip, old, new)


class Pair:
    # Retry only if a whole window failed. At most one change per revision.
    max_rounds = 3

    def __init__(self, engine, clip):
        self.engine = engine
        self.clip = clip
        self.epoch = None

    def reset(self, command):
        if self.epoch is not None:
            for s in (1, 2):
                if not self.engine.reset(s):
                    raise RuntimeError("incomplete pair cleanup")
        self.epoch = command["epoch"]
        self.mode = command["mode"]
        self.seed = command["seed"]
        self.pos = 0
        self.seq = 0
        self.text = None
        self.revision = -1
        self.start = 0
        self.guide = Guidance(self.seed)
        self.checks = [None, None]
        self.anchor = None
        self.round = 0
        self.old_text = None
        self.observations = []
        self.opening = self.initial_opening = 9
        self.totals = [0, 0]
        self.examined = 0
        self.at = [None, None]
        self.cost = [None, None]
        self.check_cost = [None, None]
        self.clip.features = self.clip.texts = None

    def decision(self, i):
        state = self.checks[i]
        if state is None:
            return {}
        return {
            "cost": self.check_cost[i],
            "guess": self.names[state.last] if state.last is not None else None,
            "choices": len(self.names),
            "matched": state.matched,
            "pending": state.pending,
            "count": state.count,
            "skipped": state.skipped,
        }

    def pin_status(self):
        if self.anchor is None:
            return None
        judged = sum(gate.count for gate in self.checks if gate is not None)
        status = self.anchor.status()
        return {
            **status,
            "round": self.round,
            "round_limit": self.max_rounds,
            "retrying": self.can_retry(),
            "correction_checks": judged,
            "selection_checks": (self.round - 1) * status["limit"] + status["count"],
            "evaluations": getattr(self.clip, "evaluations", 0) - self.start_count,
            "previous": self.initial_opening,
            "observations": self.observations.copy(),
        }

    def can_retry(self):
        return (
            self.anchor is not None
            and not self.anchor.wanted
            and self.anchor.applied is None
            and self.round < self.max_rounds
        )

    def begin_round(self):
        self.round += 1
        self.observations = []
        self.anchor = picker(self.engine, self.clip, self.old_text, self.text)

    def switch(self, requested):
        types = MODES[self.mode]
        self.at = [None, None]
        self.cost = [None, None]
        self.check_cost = [None, None]
        self.start = self.seq + 1
        self.checks = [None, None]
        self.anchor = None
        self.round = 0
        self.observations = []
        self.initial_opening = self.opening
        self.start_count = getattr(self.clip, "evaluations", 0)
        old, self.text = self.text, requested
        self.old_text = old
        if old is None:
            return []
        if types[1] in ("pin", "clip_pin"):
            self.begin_round()
        self.names, self.captions, target = candidates(old, requested)
        self.checks = [
            Check(target) if typ in ("clip", "clip_pin") else None for typ in types
        ]
        return [i for i, typ in enumerate(types) if typ == "direct"]

    def step(self, command):
        from longlive.inference.encoding import native_jpeg
        from longlive.inference.request import Request
        import numpy as np
        import time

        if self.epoch != command["epoch"]:
            self.reset(command)
        assert command["seed"] == self.seed and command["mode"] == self.mode
        requested = command["text"]
        if requested != self.text:
            actions = self.switch(requested)
        else:
            if self.can_retry():
                self.begin_round()
            actions = [
                i
                for i, gate in enumerate(self.checks)
                if gate is not None and gate.begin(command["buffer"])
            ]
        correction = None
        if len(actions) == 1:
            self.guide.row = actions[0]
            correction = self.guide
        elif len(actions) == 2:
            correction = JointGuidance(self.guide)
        assert command["revision"] >= self.revision
        self.revision = command["revision"]
        reqs = [
            Request(i, self.seed, self.text, self.pos, self.revision) for i in (1, 2)
        ]
        t0 = time.monotonic()
        frames, stages, _ = self.engine.generate(reqs, correction=correction)
        elapsed = round((time.monotonic() - t0) * 1000)
        if actions:
            costs = (
                correction.costs()
                if len(actions) == 2
                else [round(stages["correction"])]
            )
            for action, cost in zip(actions, costs, strict=True):
                self.totals[action] += 1
                self.at[action] = self.seq + 1
                self.cost[action] = cost
        self.pos += 3
        same = np.array_equal(frames[1], frames[2])
        a = native_jpeg(frames[1])
        b = a if same else native_jpeg(frames[2])
        left_before, before = self.decision(0), self.decision(1)
        pin_before = self.pin_status()
        check_ms = None
        for i, gate in enumerate(self.checks):
            if gate is None or not gate.wanted:
                continue
            begin = time.monotonic()
            gate.see(self.clip.vote((a, b)[i][-1], self.captions))
            self.check_cost[i] = round((time.monotonic() - begin) * 1000)
            if i == 1:
                self.examined += 1
                check_ms = self.check_cost[i]
        if self.anchor is not None and self.anchor.wanted:
            end = self.seq + len(b)
            self.anchor.inspect(b[-1], end)
            result = self.anchor.status()
            self.observations.append(
                {
                    "end": end,
                    "guess": result["guess"],
                    "qualified": result["matched"] > pin_before["matched"],
                    "score": round(self.anchor.score, 4),
                    "gap": round(self.anchor.gap, 4),
                }
            )
            if result["changed"]:
                self.opening = result["best"]
        result = {
            "kind": "block",
            "epoch": self.epoch,
            "revision": self.revision,
            "start": self.start,
            "seq": self.seq,
            "n": len(a),
            "same": same,
            "at": self.at,
            "cost": self.cost,
            "totals": self.totals,
            "examined": self.examined,
            "ms": elapsed,
            "correction_ms": round(stages.get("correction", 0), 1),
            "check_ms": check_ms,
            "before": before,
            "after": self.decision(1),
            "left_before": left_before,
            "left_after": self.decision(0),
            "pin_before": pin_before,
            "pin_after": self.pin_status(),
        }
        self.seq += len(a)
        return result, zip(a, b, strict=True)


def run(channel):
    def emit(kind, **data):
        channel.sendall(json.dumps(dict(kind=kind, **data)).encode() + b"\n")

    emit("stage", step="libraries")
    logging.disable(logging.CRITICAL)
    from longlive.inference import scope_model
    from longlive.inference.engine import Engine
    from longlive.consistency.observer import Observer
    from longlive.prompts import PROMPTS

    # Never send raw model log strings or prompt contents to the log.
    def progress(event, **data):
        if event in {"loaded", "merged", "truncated", "staged"}:
            emit("stage", step=event)

    scope_model.emit = progress
    emit("stage", step="clip")
    clip = Observer(Path(os.environ["PAIR_CLIP"]))
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (384, 224)).save(buf, "JPEG")
    clip.vote(buf.getvalue(), candidates(PROMPTS[4], PROMPTS[8])[1])
    emit("stage", step="longlive")
    engine = Engine(2, 384, 224, packed=True, release_text=True)
    pair = Pair(engine, clip)
    emit("ready")
    reader = channel.makefile("rb")
    while raw := reader.readline(16384):
        if not raw.endswith(b"\n"):
            raise ValueError("invalid block command")
        result, frames = pair.step(json.loads(raw))
        emit(**result)
        for a, b in frames:
            channel.sendall(struct.pack("!II", len(a), len(b)) + a + b)


if __name__ == "__main__":
    # If the private control process dies, promptly release just this job.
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
