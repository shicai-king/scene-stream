"""Ordered attention and a fixed-address CUDA recording per batch size.

For each position the first three latent frames are anchors. The next
three hold history and the last three hold the current block. Rotary
positions may differ per row after all nine positions are filled.
"""

import torch
from types import SimpleNamespace
from contextlib import contextmanager
from scope.core.pipelines.longlive.modules import causal_model as cm

D = torch.device("cuda", 0)


def sinusoidal(dim, position):
    half = dim // 2
    pos = position.double()
    angle = torch.outer(
        pos, torch.pow(10000, -torch.arange(half, device=pos.device, dtype=pos.dtype).div(half))
    )
    return torch.cat([torch.cos(angle), torch.sin(angle)], dim=1)


def no_op(model, cache, changes, **kwargs):
    return


class CacheKernel:
    def __init__(self):
        self.rope_key = self.rope_table = None
        self.starts = None
        self.graph_table = None
        self.fused = None
        self.normalize = False
        self.read_history = cm.attention

    def phase(self, f, h, w, freqs, origins):
        if self.graph_table is not None:
            return self.graph_table
        key = (f, h, w, freqs.data_ptr(), origins)
        if key != self.rope_key:
            c = freqs.shape[-1]
            tf, hf, wf = freqs.split([c - 2 * (c // 3), c // 3, c // 3], 1)
            tables = [
                torch.cat(
                    [
                        tf[o : o + f, None, None, :].expand(f, h, w, -1),
                        hf[None, :h, None, :].expand(f, h, w, -1),
                        wf[None, None, :w, :].expand(f, h, w, -1),
                    ],
                    dim=-1,
                ).reshape(f * h * w, 1, c)
                for o in origins
            ]
            self.rope_table = torch.stack(tables)
            self.rope_key = key
        return self.rope_table

    def calc(
        self,
        m,
        x,
        seq_lens,
        grid_sizes,
        freqs,
        block_mask,
        kv_cache=None,
        current_start=0,
        cache_start=None,
        sink_recache_after_switch=False,
    ):
        assert kv_cache is not None and not sink_recache_after_switch
        b, s = x.shape[:2]
        heads, hd = m.num_heads, m.head_dim
        f, h, w = grid_sizes[0].tolist()
        t = h * w
        assert f % 3 == 0 and s == f * t and m.sink_size == 3
        start = current_start // t
        ends = (start + f) * t
        K, V = kv_cache["k"], kv_cache["v"]
        cap = K.shape[1] // t
        assert cap % 3 == 0 and 6 <= cap <= 12 and cap >= f and K.shape[0] == b
        stop = min(cap * t, ends)
        starts = self.starts or (start,)
        assert len(starts) in (1, b) and (len(set(starts)) == 1 or min(starts) + f >= cap)
        if self.normalize:
            q = m.q(x).view(b, s, heads, hd)
            k = m.k(x).view(b, s, heads, hd)
        else:
            q = m.norm_q(m.q(x)).view(b, s, heads, hd)
            k = m.norm_k(m.k(x)).view(b, s, heads, hd)
        v = m.v(x).view(b, s, heads, hd)
        phase = self.phase(f, h, w, freqs, starts)

        def rotate(z):
            zc = torch.view_as_complex(z.double().reshape(b, s, heads, hd // 2, 2))
            return torch.view_as_real(zc * phase).flatten(3).type_as(v)

        if self.fused is None:
            q, k = rotate(q), rotate(k)
        else:
            q, k = self.fused(q, k, phase, (m.norm_q, m.norm_k) if self.normalize else None)
            assert q.dtype == v.dtype
        # Move the retained frames only on the first visit to each new triplet.
        if start + f > cap and ends != kv_cache.get("_end") and f == 3 and cap > 6:
            K[:, 3 * t : (cap - 3) * t].copy_(K[:, 6 * t : cap * t].clone())
            V[:, 3 * t : (cap - 3) * t].copy_(V[:, 6 * t : cap * t].clone())
        kv_cache["_end"] = ends
        left = stop - s
        protect = 3 * t if f > 3 and start > 0 else 0
        off = max(left, protect) - left
        K[:, left + off : stop].copy_(k[:, off:])
        V[:, left + off : stop].copy_(v[:, off:])
        y = self.read_history(q, K[:, :stop], V[:, :stop])
        return m.o(y.flatten(2)), (ends, stop, None)


@contextmanager
def ordered_attention():
    original = cm.CausalWanSelfAttention.forward
    apply = cm.CausalWanModel._apply_cache_updates
    old = cm.sinusoidal_embedding_1d
    kernel = CacheKernel()
    try:
        cm.CausalWanSelfAttention.forward = lambda m, *a, **kw: kernel.calc(m, *a, **kw)
        cm.CausalWanModel._apply_cache_updates = no_op
        cm.sinusoidal_embedding_1d = sinusoidal
        yield kernel
    finally:
        cm.CausalWanSelfAttention.forward = original
        cm.CausalWanModel._apply_cache_updates = apply
        cm.sinusoidal_embedding_1d = old


class Recorder:
    def __init__(self, g, kernel):
        self.kernel = kernel
        self.g = g
        self.forward = g._call_model
        self.book = {}
        self.cache_pointer = None
        self.pool = torch.cuda.graph_pool_handle()
        self.stream = torch.cuda.Stream(device=D)
        self.n = 0

    def call(self, x, **kw):
        # Static shapes and slot ownership are checked before any replay.
        kern = self.kernel
        t = kw["t"]
        c = kw["crossattn_cache"]
        kv = kw["kv_cache"]
        b, _, nf, hh, ww = x.shape
        span = hh * ww // 4
        origin = int(kw["current_start"]) // span
        window = kv[0]["k"].shape[1] // span
        if nf != 3 or origin < window or not c[0]["is_init"]:
            return self.forward(x, **kw)
        assert kw["sink_recache_after_switch"] is False
        pointer = kv[0]["k"].data_ptr()
        if self.cache_pointer is None:
            self.cache_pointer = pointer
        assert self.cache_pointer == pointer
        end = (origin + nf) * span
        shift = kv[0].get("_end") != end
        key = (shift, t.dtype, x.shape)
        phase = kern.phase(nf, hh // 2, ww // 2, self.g.model.freqs, kern.starts or (origin,))
        if key not in self.book:
            ph = phase.clone()
            x_in = x.contiguous().clone()
            t_in = t.clone()
            ctx = kw["context"].clone()
            stable = [{"k": z["k"].clone(), "v": z["v"].clone(), "is_init": True} for z in c]
            graph = torch.cuda.CUDAGraph()
            kern.graph_table = ph
            try:
                with torch.cuda.graph(graph, pool=self.pool, stream=self.stream):
                    y = self.forward(x_in, **dict(kw, t=t_in, context=ctx, crossattn_cache=stable))
            finally:
                kern.graph_table = None
            rec = SimpleNamespace(
                x=x_in, t=t_in, ctx=ctx, phase=ph, cross=stable, owner=c[0]["k"], graph=graph, y=y
            )
            self.book[key] = rec
        rec = self.book[key]
        if rec.owner is not c[0]["k"]:
            for dst, src in zip(rec.cross, c):
                dst["k"].copy_(src["k"])
                dst["v"].copy_(src["v"])
            rec.owner = c[0]["k"]
            rec.ctx.copy_(kw["context"])
        rec.x.copy_(x)
        rec.t.copy_(t)
        rec.phase.copy_(phase)
        rec.graph.replay()
        self.n += 1
        if shift:
            for entry in kv:
                entry["_end"] = end
        return rec.y

    def clear(self):
        for rec in self.book.values():
            rec.owner = None
            rec.ctx.zero_()
            rec.x.zero_()
            for x in rec.y if isinstance(rec.y, (list, tuple)) else [rec.y]:
                x.zero_()
            for layer in rec.cross:
                layer["k"].zero_()
                layer["v"].zero_()
