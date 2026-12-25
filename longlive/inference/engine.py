"""Bounded, single-threaded dynamic batching on the pinned Scope backend.

The resident cache is packed only on changes of batch membership. Histories
follow unique sessions, not row numbers. Only the leading rows are visible
to each launch. The owning process serializes all calls between blocks.
"""

from __future__ import annotations

import gc
import weakref
from contextlib import contextmanager

import torch
from scope.core.pipelines.process import postprocess_chunk
from scope.core.pipelines.longlive.modular_blocks import ALL_BLOCKS
from scope.core.pipelines.wan2_1.blocks.prepare_latents import PrepareLatentsBlock
from scope.core.pipelines.wan2_1.utils import initialize_crossattn_cache, initialize_kv_cache

from longlive.inference.scheduling import Placement
from longlive.inference.attention import Recorder, ordered_attention
from longlive.inference.scope_model import (
    D,
    DT,
    prompt_text,
    PendingText,
    blocks,
    byte_video,
    constrain,
    deferred_load,
    fresh,
    params,
    prefix,
    split_vae,
    sync,
)


def view(cache, left, right):
    return [dict(layer, k=layer["k"][left:right], v=layer["v"][left:right]) for layer in cache]


class Timings:
    def __init__(self):
        self.events = []
        self.mark("begin")

    def mark(self, name):
        ev = torch.cuda.Event(enable_timing=True)
        ev.record()
        self.events.append((name, ev))

    def result(self):
        sync()
        return {
            k: round(a.elapsed_time(b), 4) for (_, a), (k, b) in zip(self.events, self.events[1:])
        }


class Engine:
    def __init__(
        self,
        maximum,
        width,
        height,
        *,
        graph_sizes=(),
        joint=True,
        fused=False,
        packed=False,
        normalize=False,
        release_text=False,
    ):
        constrain()
        self.width, self.height = width, height
        self.placement = Placement(maximum)
        self.graph_sizes = frozenset(graph_sizes)
        self.joint = joint
        self.packed = packed
        self.release_text = release_text
        self.early_releases = 0
        if normalize and not fused:
            raise ValueError("merged normalization requires fused rotation")
        self.pool = deferred_load(width, height)
        self.c = self.pool.components
        self.gen = self.c.generator
        self.span = width // 16 * (height // 16)
        assert self.c.config.local_attn_size == 9 and self.c.config.global_sink
        assert self.c.config.num_frame_per_block == 3
        self.kv = initialize_kv_cache(self.gen, maximum, DT, D, 9, self.span)
        self.pre = [
            ALL_BLOCKS[k]()
            for k in (
                "text_conditioning",
                "embedding_blending",
                "set_timesteps",
                "setup_caches",
                "set_transformer_blocks_local_attn_size",
            )
        ] + [PrepareLatentsBlock(), ALL_BLOCKS["recache_frames"]()]
        self.post = [ALL_BLOCKS[k]() for k in ("prepare_recache_frames", "prepare_next")]
        self.slots = {}
        self.prepared = {}
        self.consumed = 0
        self.discarded = 0
        self.cross = None
        self.last = ()
        self.graphs = {}
        self.patch = ordered_attention()
        self.kernel = self.patch.__enter__()
        if fused:
            from longlive.inference.rotation import rotate

            self.kernel.fused = rotate
            self.kernel.normalize = normalize

    @contextmanager
    def forward(self, size):
        """CUDA graphs point to our permanent row-zero allocation."""
        if size not in self.graph_sizes:
            yield
            return
        if size not in self.graphs:
            self.graphs[size] = Recorder(self.gen, self.kernel)
        assert "_call_model" not in self.gen.__dict__
        self.gen._call_model = self.graphs[size].call
        try:
            yield
        finally:
            del self.gen._call_model

    def bind(self, request):
        assert request.position == 0
        q = fresh(self.pool, self.width, self.height, request.seed, split_vae(self.c.vae))
        r = self.placement.bind(request.session)
        q.state.set("kv_cache", view(self.kv, r, r + 1))
        self.slots[request.session] = q

    def reset(self, session):
        """No queued GPU tasks touch this session before reset on this thread."""
        if session not in self.slots:
            return False
        q = self.slots.pop(session)
        self._forget(session)
        refs = [weakref.ref(q), weakref.ref(q.components.vae)]
        q.components.vae.clear_cache()
        del q
        self.last = ()
        if self.cross is not None:
            for layer in self.cross:
                layer["k"].zero_()
                layer["v"].zero_()
        self.cross = None
        for rec in self.graphs.values():
            rec.clear()
        row = self.placement.rows.index(session)
        for layer in self.kv:
            for k in ("k", "v"):
                layer[k][row].zero_()
        if any(old() is not None for old in refs):
            gc.collect()
        sync()
        if any(old() is not None for old in refs):
            raise RuntimeError("retained retired model state")
        self.placement.release(session)
        return True

    def close(self):
        try:
            for s in list(self.slots):
                self.reset(s)
            self.graphs.clear()
            sync()
        finally:
            self.patch.__exit__(None, None, None)

    def pack(self, requests):
        for req in requests:
            if req.session not in self.slots:
                self.bind(req)
        by_session = {r.session: r for r in requests}
        sessions, swaps = self.placement.pack([x.session for x in requests])
        for a, b in swaps:
            for layer in self.kv:
                for k in ("k", "v"):
                    x = layer[k]
                    temp = x[a].clone()
                    x[a].copy_(x[b])
                    x[b].copy_(temp)
            for r in (a, b):
                key = self.placement.rows[r]
                if key is not None:
                    self.slots[key].state.set("kv_cache", view(self.kv, r, r + 1))
        items = [by_session[s] for s in sessions]
        qs = [self.slots[s] for s in sessions]
        for r, q in zip(items, qs, strict=True):
            assert (
                q.state.get("current_start_frame") == r.position
                and q.state.get("base_seed") == r.seed
            )
        return sessions, items, qs, len(swaps)

    def _forget(self, session):
        cached = self.prepared.pop(session, None)
        if cached:
            cached[2].zero_()
            self.discarded += 1

    def prefetch(self, items):
        """Prepare the latest text only. Never advance the video or edit its KV."""
        requests = {}
        for r in items:
            if r.session not in self.slots:
                continue
            self._forget(r.session)
            requests[r.session] = prompt_text(r.prompt)
        if not requests:
            return 0
        batch = PendingText(self.c.text_encoder, requests)
        with torch.autocast("cuda", dtype=DT):
            batch.evaluate()
        sync()
        for r in items:
            if r.session in requests:
                self.prepared[r.session] = (r.revision, r.prompt, batch.rows.pop(r.session))
        return len(requests)

    def prepare(self, items, qs, timer):
        texts = {
            r.session: prompt_text(r.prompt)
            for q, r in zip(qs, items)
            if q.first_call
            or q.state.get("_text_conditioning_last_encoded_prompts")
            != [dict(text=prompt_text(r.prompt), weight=1.0)]
        }
        ready = {}
        for r in items:
            candidate = self.prepared.get(r.session)
            if candidate is None:
                continue
            if candidate[:2] == (r.revision, r.prompt) and r.session in texts:
                ready[r.session] = self.prepared.pop(r.session)[2]
                self.consumed += 1
            else:
                self._forget(r.session)
        pending = {s: text for s, text in texts.items() if s not in ready}
        batch = PendingText(self.c.text_encoder, pending)
        if pending:
            # Match the precision of the pinned text-conditioning block.
            with torch.autocast("cuda", dtype=DT):
                batch.evaluate()
            ready.update(batch.rows)
        batch.requests = texts
        batch.rows = ready
        timer.mark("text")
        for q, r in zip(qs, items):
            # SetupCaches reuses precisely this row's tensors. During initial
            # fill the pinned code handles short recaches and frame zero.
            q.components.add(
                "text_encoder", lambda text_prompts, key=r.session: batch.get(key, text_prompts)
            )
            try:
                prefix(
                    q,
                    self.pre if r.position <= 9 else self.pre[:-1],
                    params(int(not q.first_call), r.prompt),
                )
            finally:
                q.components.add("text_encoder", self.c.text_encoder)
            assert q.state.get("current_start_frame") == r.position
        assert not batch.rows and batch.done == set(texts)
        timer.mark("prepare")
        return [i for i, q in enumerate(qs) if q.state.get("conditioning_embeds_updated")]

    def refresh(self, qs, starts, rows, kv, emb):
        # The first three are read-only anchors after position 9. The other
        # six queries still read all nine keys. Touch only changed rows.
        spans = []
        for r in rows:
            if spans and spans[-1][1] == r:
                spans[-1] = (spans[-1][0], r + 1)
            else:
                spans.append((r, r + 1))
        for left, right in spans:
            buf = torch.cat([q.state.get("recache_buffer")[:, -6:] for q in qs[left:right]])
            self.kernel.starts = tuple(s - 6 for s in starts[left:right])
            self.gen(
                noisy_image_or_video=buf,
                conditional_dict={"prompt_embeds": emb[left:right]},
                timestep=torch.zeros((right - left, 6), device=D, dtype=torch.long),
                kv_cache=view(kv, left, right),
                crossattn_cache=[{"is_init": False} for _ in kv],
                update_bank=False,
                q_bank=True,
                update_cache=True,
                is_recache=True,
                current_start=(starts[left] - 6) * self.span,
                sink_recache_after_switch=False,
            )
        self.kernel.starts = None

    def decode(self, qs, x):
        if not self.joint or len(qs) == 1:
            return [
                postprocess_chunk(q.components.vae.decode_to_pixel(x[i : i + 1], use_cache=True))
                for i, q in enumerate(qs)
            ]
        # The Tiny AutoEncoder's only time-dependent decode inputs are its
        # first-call flag, frames emitted, and each MemBlock's previous frame.
        decoders = [q.components.vae for q in qs]
        fresh_batch = decoders[0]._first_decode
        assert all(d._first_decode == fresh_batch for d in decoders)
        decoder = split_vae(self.c.vae)
        if not fresh_batch:
            decoder._first_decode = False
            decoder.model._frames_output = decoders[0].model._frames_output
            decoder.model._decoder_mem = [
                torch.cat(tensors)
                for tensors in zip(*(d.model._decoder_mem for d in decoders), strict=True)
            ]
        rgb = decoder.decode_to_pixel(x, use_cache=True)
        for i, d in enumerate(decoders):
            d._first_decode = False
            d.model._frames_output += rgb.shape[1]
            d.model._decoder_mem = [m[i : i + 1].clone() for m in decoder.model._decoder_mem]
        return [postprocess_chunk(rgb[i : i + 1]) for i in range(len(qs))]

    def generate(self, requests, *, correction=None):
        timer = Timings()
        size = len(requests)
        assert size and len({min(r.position, 12) for r in requests}) == 1
        sessions, items, qs, swaps = self.pack(requests)
        timer.mark("pack")
        starts = tuple(r.position for r in items)
        owner = tuple((r.session, r.prompt) for r in items)
        # The cross-attention cache encodes text for this exact ordered
        # group. On a different owner or prompt it will be rebuilt anyway.
        # Don't retain it during text encoding and video-history refresh.
        # This does not touch any room's self-attention KV or VAE state.
        if self.release_text and self.cross is not None and owner != self.last:
            self.cross = None
            self.last = ()
            self.early_releases += 1
        changed = self.prepare(items, qs, timer)
        kv = view(self.kv, 0, size)
        emb = torch.cat([q.state.get("conditioning_embeds") for q in qs])
        if starts[0] > 9 and changed:
            self.refresh(qs, starts, changed, kv, emb)
        if not self.cross or owner != self.last or changed:
            self.cross = initialize_crossattn_cache(self.gen, size, DT, D)
            self.last = owner
        args = dict(
            conditional_dict={"prompt_embeds": emb},
            kv_cache=kv,
            crossattn_cache=self.cross,
            current_start=starts[0] * self.span,
            current_end=(starts[0] + 3) * self.span,
        )
        for layer in kv:
            layer["_end"] = starts[0] * self.span
        x = torch.cat([q.state.get("latents") for q in qs])
        timer.mark("refresh")

        def noise():
            return torch.cat(
                [
                    torch.randn(
                        x[r : r + 1].shape,
                        device=D,
                        dtype=x.dtype,
                        generator=q.state.get("generator"),
                    )
                    for r, q in enumerate(qs)
                ]
            )

        # The interactive two-stream experiment can supply a detached guidance
        # calculation. Run it outside the live per-session cache and CUDA graphs.
        residual = None
        if correction is not None:
            assert min(starts) > 0
            residual = correction(self, items, qs, x)
            assert residual.shape == x.shape and residual.dtype == torch.float32
            timer.mark("correction")
        self.kernel.starts = starts
        try:
            with self.forward(size):
                # Four steps on first generation, then two steps with
                # alternating second noise level, based on each room's age.
                steps = [1.0, 0.9375, 5 / 6, 0.625] if not starts[0] else [1.0, None]
                for j, s in enumerate(steps):
                    if s is None:
                        levels = [5 / 6 if start // 3 % 2 else 0.625 for start in starts]
                        t = torch.tensor(
                            [[1000 * v] * 3 for v in levels], device=D, dtype=torch.float32
                        )
                        s = torch.tensor(levels, device=D, dtype=torch.float32).view(
                            size, 1, 1, 1, 1
                        )
                    else:
                        t = torch.full((size, 3), 1000 * s, device=D, dtype=torch.float32)
                    if j:
                        x = ((1 - s) * x.float() + s * noise().float()).to(DT)
                    velocity, _ = self.gen(
                        noisy_image_or_video=x, timestep=t, q_bank=j == 0, **args
                    )
                    estimate = x.float() - s * velocity.float()
                    if j == 0 and residual is not None:
                        estimate.add_(residual)
                    x = estimate.to(DT)
                    del estimate
                timer.mark("denoise")
                noisy = (0.98 * x.float() + 0.02 * noise().float()).to(DT)
                v, _ = self.gen(
                    noisy_image_or_video=noisy,
                    timestep=torch.zeros((size, 3), dtype=DT, device=D),
                    update_cache=True,
                    **args,
                )
                x = (noisy.float() - 0.02 * v.float()).to(DT)
                timer.mark("writeback")
        finally:
            self.kernel.starts = None
        rgb = self.decode(qs, x)
        timer.mark("decode")
        for i, q in enumerate(qs):
            q.state.set("latents", x[i : i + 1].clone())
            blocks(q, self.post)
            assert q.state.get("current_start_frame") == starts[i] + 3
        if self.packed:
            # Interleave RGB channels on the GPU before a single D2H copy.
            # Views are read-only and never exposed across sessions.
            stacked = torch.stack(rgb).mul_(255).round_().clamp_(0, 255).byte()
            array = stacked.contiguous().cpu().numpy()
            array.setflags(write=False)
            frames = dict(zip(sessions, array, strict=True))
        else:
            frames = {s: byte_video(y) for s, y in zip(sessions, rgb)}
        timer.mark("copy")
        assert all(len(y) == (12 if starts[0] else 9) for y in frames.values())
        return frames, timer.result(), swaps
