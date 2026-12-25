"""Residual Guidance for Real-Time Interactive Video Generation (Park et al.)."""


class Guidance:
    """One temporary re-estimate, never writing into live stream history."""

    def __init__(self, seed, sessions=(1, 2)):
        import torch
        from longlive.inference.scope_model import D

        self.sessions = tuple(sessions)
        self.random = [
            torch.Generator(device=D).manual_seed(seed + 901273) for _ in self.sessions
        ]
        self.row = 0

    def __call__(self, engine, items, qs, x):
        import torch

        assert engine.kernel.starts is None and not engine.graphs
        assert tuple(r.session for r in items) == self.sessions
        i = self.row
        q = qs[i]
        prev = q.state.get("recache_buffer")[:, -3:]
        assert prev.shape == x[i : i + 1].shape
        eps = torch.randn(
            prev.shape, device=x.device, dtype=x.dtype, generator=self.random[i]
        )
        noisy = (0.15 * prev.float() + 0.85 * eps.float()).to(x.dtype)

        # The ordered, eager attention path at position zero fully overwrites
        # the visible three frames before each layer reads them. This scratch
        # pair may therefore be shared by layers, never with live video.
        scratch = {
            name: torch.zeros_like(
                engine.kv[0][name][:1, : 6 * engine.span],
                memory_format=torch.contiguous_format,
            )
            for name in ("k", "v")
        }
        velocity, _ = engine.gen(
            noisy_image_or_video=noisy,
            timestep=torch.full((1, 3), 850.0, device=x.device),
            conditional_dict={"prompt_embeds": q.state.get("conditioning_embeds")},
            kv_cache=[dict(scratch) for _ in engine.kv],
            crossattn_cache=[{"is_init": False} for _ in engine.kv],
            current_start=0,
            current_end=3 * engine.span,
            q_bank=True,
        )
        delta = torch.zeros_like(x, dtype=torch.float32)
        delta[i : i + 1].copy_(noisy.float() - 0.85 * velocity.float() - prev.float())
        return delta
