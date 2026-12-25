"""One controller per independent stream, shared by the replay and the live demo."""

from __future__ import annotations

from copy import copy
from time import perf_counter

from longlive.consistency.anchor import AnchorPicker
from longlive.consistency.policy import Check, candidates
from longlive.consistency.guidance import Guidance
from longlive.inference.request import Request

MODES = ("plain", "residual", "opening", "both")


class Stream:
    def __init__(self, session, seed, mode="both", guide=None):
        if mode not in MODES:
            raise ValueError("unknown comparison arm")
        self.session, self.seed, self.mode = session, seed, mode
        self.pos = self.revision = self.round = 0
        self.text = self.check = self.anchor = None
        self.guide = guide
        self.opening = 9

    @property
    def frames(self):
        return max(0, 4 * self.pos - 3)

    def _window(self, engine, observer):
        self.round += 1
        self.anchor = AnchorPicker(engine, self.session, observer, self.old, self.text)

    def prepare(self, engine, observer, text: str, buffered: int):
        if text != self.text:
            self.old, self.text = self.text, text
            self.revision += 1
            self.check = self.anchor = None
            self.round = 0
            if self.old is not None:
                self.names, self.captions, target = candidates(self.old, text)
                if self.mode in ("residual", "both"):
                    self.check = Check(target)
                if self.mode in ("opening", "both"):
                    self._window(engine, observer)
        elif (
            self.anchor
            and not self.anchor.wanted
            and not self.anchor.applied
            and self.round < 3
        ):
            self._window(engine, observer)
        self.correct = bool(self.check and self.check.begin(buffered))
        return Request(self.session, self.seed, text, self.pos, self.revision)

    def finish(self, observer, last_jpeg):
        self.pos += 3
        before = observer.evaluations
        result = dict(end=self.frames, corrected=self.correct)
        start = perf_counter()
        if self.check and self.check.wanted:
            self.check.see(observer.vote(last_jpeg, self.captions))
            result["on_target"] = self.check.matched
        if self.anchor and self.anchor.wanted:
            self.anchor.inspect(last_jpeg, self.frames)
            if self.anchor.applied:
                self.opening = self.anchor.best
            result.update(
                gap=round(self.anchor.gap, 5),
                score=round(self.anchor.score, 5),
                window=self.round,
                matches=self.anchor.matched,
                selected=self.anchor.best,
                applied=self.anchor.applied,
            )
        result.update(
            evaluations=observer.evaluations - before,
            inspect_ms=round(1000 * (perf_counter() - start), 3),
        )
        return result


def corrections(streams):
    """Use the engine's actual packed order. Each stream owns its noise generator."""
    if not any(stream.correct for stream in streams):
        return None
    by_id = {s.session: s for s in streams}

    def apply(engine, items, qs, x):
        ordered = [by_id[r.session] for r in items]
        guide = copy(ordered[0].guide)
        guide.sessions = tuple(s.session for s in ordered)
        guide.random = [s.guide.random[0] for s in ordered]
        change = None
        for guide.row, stream in enumerate(ordered):
            if stream.correct:
                delta = guide(engine, items, qs, x)
                if change is None:
                    change = delta
                else:
                    change.add_(delta)
        return change

    return apply


def create_stream(session, seed, mode="both"):
    return Stream(session, seed, mode, Guidance(seed, (session,)))


def generate(engine, observer, streams, prompts, minimum):
    from longlive.inference.encoding import native_jpeg

    requests = [
        s.prepare(engine, observer, prompts[s.session], minimum) for s in streams
    ]
    start = perf_counter()
    frames, times, swaps = engine.generate(requests, correction=corrections(streams))
    elapsed = perf_counter() - start
    packets = {i: native_jpeg(rgb) for i, rgb in frames.items()}
    encode = perf_counter() - start - elapsed
    checks = {s.session: s.finish(observer, packets[s.session][-1]) for s in streams}
    return (
        frames,
        packets,
        dict(
            swaps=swaps,
            stages=times,
            generation_ms=round(1000 * elapsed, 3),
            jpeg_ms=round(1000 * encode, 3),
            total_ms=round(1000 * (perf_counter() - start), 3),
            decisions=checks,
        ),
    )
