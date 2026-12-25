"""Opt-in replacement of the retained opening on the private, eager engine."""

from __future__ import annotations

import math
import weakref

from longlive.consistency.policy import candidates


def replace_opening(engine, session, source, latent):
    """Build all layers at time zero without reading the old scene or using RNG."""
    import torch

    if engine.graphs or engine.kernel.starts is not None:
        raise RuntimeError("only valid between eager generation calls")
    if (
        engine.slots.get(session) is not source
        or source.state.get("current_start_frame") <= 9
    ):
        raise RuntimeError("session changed or initial window is incomplete")
    n = 3 * engine.span
    if latent.shape[:2] != (1, 3):
        raise ValueError("expected one complete block")
    # The ordered kernel expects at least six positions. At origin it writes
    # all three visible positions before reading them. Retain separate tensors
    # for all layers so we can validate the result before touching live state.
    with torch.no_grad():
        scratch = [
            {
                key: torch.empty_like(
                    layer[key][:1, : 2 * n], memory_format=torch.contiguous_format
                )
                for key in ("k", "v")
            }
            for layer in engine.kv
        ]
        engine.gen(
            noisy_image_or_video=latent,
            conditional_dict={"prompt_embeds": source.state.get("conditioning_embeds")},
            timestep=torch.zeros((1, 3), device=latent.device, dtype=torch.long),
            kv_cache=scratch,
            crossattn_cache=[{"is_init": False} for _ in scratch],
            update_bank=False,
            q_bank=True,
            update_cache=True,
            is_recache=True,
            current_start=0,
            current_end=n,
            sink_recache_after_switch=False,
        )
        if any(part.get("_end") != n for part in scratch):
            raise RuntimeError("incomplete anchor rebuild")
        if engine.slots.get(session) is not source:
            raise RuntimeError("retired generation source")
        row = engine.placement.rows.index(session)
        for layer, block in zip(engine.kv, scratch, strict=True):
            for key in ("k", "v"):
                layer[key][row, :n].copy_(block[key][0, :n])


class AnchorPicker:
    """Keep one candidate block for a single prompt transition, never the JPEG."""

    limit = 5
    required = 2
    margin = 0.01

    def __init__(self, engine, session, clip, old: str, new: str):
        if old == new:
            raise ValueError("expected a prompt change")
        self.engine, self.session, self.clip = engine, session, clip
        source = engine.slots[session]
        self.source = weakref.ref(source)
        self.start = source.state.get("current_start_frame")
        self.names, self.texts, self.target = candidates(old, new)
        self.new = new
        self.count = self.matched = 0
        self.guess = self.best = self.applied = None
        self.best_score = -math.inf
        self.latent = None
        self.score = self.gap = None

    @property
    def wanted(self):
        return self.count < self.limit

    def inspect(self, jpeg: bytes, end: int):
        source = self.source()
        pos = self.start + (self.count + 1) * 3
        if (
            not self.wanted
            or source is None
            or self.engine.slots.get(self.session) is not source
            or source.state.get("current_start_frame") != pos
            or end != 4 * pos - 3
            or source.state.get("_text_conditioning_last_encoded_prompts")
            != [dict(text=self.new, weight=1.0)]
        ):
            raise RuntimeError("stale opening candidate")
        scores = self.clip.scores(jpeg, self.texts)
        if len(scores) != len(self.names) or not all(map(math.isfinite, scores)):
            raise ValueError("invalid image scores")
        self.count += 1
        self.guess = self.names[scores.index(max(scores))]
        self.score = scores[self.target]
        self.gap = self.score - max(v for i, v in enumerate(scores) if i != self.target)
        if self.gap >= self.margin:
            self.matched += 1
            if self.score > self.best_score:
                self.best_score = self.score
                self.best = end
                self.latent = source.state.get("recache_buffer")[:, -3:].clone()
        if not self.wanted:
            if self.matched >= self.required:
                replace_opening(self.engine, self.session, source, self.latent)
                self.applied = end + 1
            self.latent = None

    def status(self):
        return dict(
            count=self.count,
            limit=self.limit,
            matched=self.matched,
            guess=self.guess,
            best=self.best,
            changed=self.applied is not None,
            done=not self.wanted,
            applied=self.applied,
        )
