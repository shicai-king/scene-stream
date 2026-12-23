"""Load the original capacity experiment's pinned LongLive model.

Only imported by the GPU child. All text used here is synthetic. No
credentials, downloads, input from the network or service-side changes.
"""

import copy
import gc
import os
import time
from pathlib import Path
import torch
from omegaconf import OmegaConf
from scope.core.pipelines.longlive.pipeline import LongLivePipeline
from scope.core.pipelines.wan2_1.vae import create_vae
from scope.core.pipelines.components import ComponentsManager
from scope.core.pipelines.blending import EmbeddingBlender
from diffusers.modular_pipelines import PipelineState
from scope.core.pipelines.longlive import pipeline as pll
from scope.core.pipelines.longlive.modules import causal_model as cm

D = torch.device("cuda", 0)
DT = torch.bfloat16
now = time.monotonic
model = Path(os.environ["DAYDREAM_SCOPE_MODELS_DIR"])


def emit(event, **data):
    print(event, data, flush=True)


def constrain():
    torch.set_grad_enabled(False)
    torch.manual_seed(12345)
    card = torch.cuda.get_device_properties(D)
    limit = (float(os.environ["LAB_GIB"]) - 1) * 2**30 / card.total_memory
    if not 0 < limit <= 1:
        raise ValueError("invalid memory ceiling")
    torch.cuda.set_per_process_memory_fraction(limit, device=D)


PROMPTS = [
    "A close-up wildlife shot of a red fox in a snowy pine forest. The fox slowly turns its head, fine orange fur and white whiskers catch the clear morning sunlight. Dark green fir trees behind it, little snowflakes falling, sharp focus on the eyes, natural colors, steady camera.",
    "A small orange clownfish with bright white stripes slowly swims left through a blue coral reef. Intricate purple and yellow coral and air bubbles are visible. Clear water, underwater wildlife documentary, bright sunlight, steady camera, crisp focus.",
    "A vintage red steam train moves from right to left along a stone railway bridge across a green mountain valley, white steam trailing behind the engine. Daylight, clear blue sky, detailed landscape photography, fixed wide shot.",
    "A close-up of a blue and gold kingfisher bird sitting on a mossy tree branch by a river. The bird turns its head. Sunlight on individual feathers, a soft green forest background, sharp focus, nature documentary.",
    "A white sailboat with a single tall mast moves slowly on a sunlit blue sea, small waves, a rocky coastline in the distance. Clear blue sky, crisp detail, fixed camera.",
    "A close-up of a yellow sunflower in the summer breeze. A single bee lands on the brown center, crisp petals, sunlight, bright green field in the background. Detailed nature photography.",
    "A red fox in the snow.",
    "A close-up shot of a grey wolf in a snowy pine forest, slowly turning its head, morning sunlight, sharp focus on the eyes, fine grey fur, snowflakes falling, steady camera.",
    "A green sea turtle swimming past a purple coral reef, slowly moving its flippers. Clear turquoise water and natural sunlight. Steady underwater documentary camera.",
    "A red tram moves down a cobblestone street in Lisbon, yellow houses, blue sky, sunny afternoon, steady street-level shot.",
]
STEPS = {4: [1000, 750, 500, 250]}


def sync():
    for i in range(torch.cuda.device_count()):
        torch.cuda.synchronize(i)


def stats():
    return [
        [
            round(get(i) / 2**20, 2)
            for get in (
                torch.cuda.memory_allocated,
                torch.cuda.max_memory_allocated,
                torch.cuda.memory_reserved,
                torch.cuda.max_memory_reserved,
            )
        ]
        for i in range(torch.cuda.device_count())
    ]


def reset():
    sync()
    gc.collect()
    torch.cuda.empty_cache()
    for i in range(torch.cuda.device_count()):
        torch.cuda.reset_peak_memory_stats(i)


def build(width=384, height=224, vae="wan", seed=42, device=D):
    t = now()
    cfg = OmegaConf.create(
        dict(
            model_dir=str(model),
            height=height,
            width=width,
            base_seed=seed,
            vae_type=vae,
            generator_path=str(model / "LongLive-1.3B/models/longlive_base.pt"),
            lora_path=str(model / "LongLive-1.3B/models/lora.pt"),
            text_encoder_path=str(model / "WanVideo_comfy/umt5-xxl-enc-fp8_e4m3fn.safetensors"),
            tokenizer_path=str(model / "Wan2.1-T2V-1.3B/google/umt5-xxl"),
        )
    )

    def stage(name):
        emit("stage", name=name, seconds=round(now() - t, 3))

    p = LongLivePipeline(cfg, device=device, dtype=DT, quantization=None, stage_callback=stage)
    sync()
    emit(
        "loaded",
        seconds=now() - t,
        mem=stats(),
        gen=type(p.components.generator.model).__name__,
        vae=vae,
    )
    return p


def fresh(p, w, h, seed=42, vae=None):
    q = copy.copy(p)
    c = q.components = ComponentsManager(p.components.config._data.copy())
    c._components = p.components._components.copy()
    c.add("embedding_blender", EmbeddingBlender(device=c.config.device, dtype=c.config.dtype))
    if vae is not None:
        c.add("vae", vae)
    c.vae.clear_cache()
    q.state = PipelineState()
    for k, v in dict(
        current_start_frame=0,
        manage_cache=True,
        kv_cache_attention_bias=1.0,
        height=h,
        width=w,
        base_seed=seed,
    ).items():
        q.state.set(k, v)
    q.first_call = True
    q.last_mode = None
    q.blocks = pll.LongLiveBlocks()
    return q


def params(i, prompt=0, steps=4):
    return dict(
        input_mode="text",
        init_cache=(i == 0),
        manage_cache=True,
        denoising_step_list=STEPS[steps] if isinstance(steps, int) else steps,
        prompts=[{"text": PROMPTS[prompt], "weight": 1.0}],
    )


def byte_video(y):
    return y.mul(255).round().clamp(0, 255).byte().cpu().contiguous().numpy()


def split_vae(v):
    # The wrapper and stream decoder each own state. Weights stay shared.
    z = copy.copy(v)
    z._modules = v._modules.copy()
    z.model = copy.copy(v.model)
    if hasattr(z.model, "clear_cache_decode"):
        z.model.clear_cache_decode()
    z.clear_cache()
    return z


def blocks(q, names):
    for part in names:
        _, q.state = part(q.components, q.state)


def prefix(q, parts, args):
    q.first_call, q.last_mode = pll.handle_mode_transition(
        q.state, q.components.vae, q.first_call, q.last_mode, args
    )
    for k, v in args.items():
        q.state.set(k, v)
    for k in ("video", "vace_ref_images", "first_frame_image", "last_frame_image", "transition"):
        if k not in args:
            q.state.set(k, None)
    pll.apply_mode_defaults_to_state(q.state, q.__class__, "text", args)
    blocks(q, parts)


def decoder(name):
    return (
        create_vae(model_dir=str(model), model_name="Wan2.1-T2V-1.3B", vae_type=name)
        .to(device=D, dtype=DT)
        .eval()
    )


def change_decoder(p, name):
    old = p.components._components.pop("vae")
    del old
    reset()
    p.components.add("vae", decoder(name))
    reset()


def truncate(p):
    t = now()
    count = 0
    for i, block in enumerate(p.components.generator.model.blocks):
        if i < 8:
            continue
        for layer in (block.self_attn.v, block.self_attn.o):
            a = layer.weight.float()
            assert a.shape == (1536, 1536)
            u, s, v = torch.linalg.svd(a, full_matrices=False, driver="gesvd")
            r = round(0.92 * s.shape[0])
            layer.weight.copy_((u[:, :r] * s[:r]) @ v[:r, :])
            count += 1
    sync()
    emit("truncated", matrices=count, rank=r, seconds=now() - t)


def fuse(p, precision="float"):
    g = p.components.generator
    t = now()
    if precision == "float":
        g.model.float()
    g.model = g.model.merge_and_unload().to(dtype=DT).eval()
    reset()
    emit("merged", mem=stats(), seconds=now() - t, precision=precision)


def extend(p, size=65536):
    c = p.components
    model = c.generator.model
    if hasattr(model, "get_base_model"):
        model = model.get_base_model()
    hd = model.dim // model.num_heads
    src = model.freqs
    new = torch.cat(
        [cm.rope_params(size, d) for d in (hd - 4 * (hd // 6), 2 * (hd // 6), 2 * (hd // 6))], dim=1
    ).to(src.device)
    assert torch.equal(new[: len(src)], src)
    model.freqs = new
    c.config._data["max_rope_freq_table_seq_len"] = size
    emit("extended", limit=size, identical=len(src), mib=new.element_size() * new.numel() / 2**20)


def deferred_load(width, height):
    """Leave text weights on host until merging the generator adapters finishes."""
    original = pll.WanTextEncoderWrapper

    class Deferred(original):
        def to(self, *args, **kwargs):
            if str(kwargs.get("device", "")).startswith("cuda"):
                return self
            return super().to(*args, **kwargs)

    pll.WanTextEncoderWrapper = Deferred
    try:
        p = build(width, height)
    finally:
        pll.WanTextEncoderWrapper = original
    extend(p)
    fuse(p)
    p.components.config._data["local_attn_size"] = 9
    truncate(p)
    change_decoder(p, "tae")
    assert p.components.text_encoder.device.type == "cpu"
    original.to(p.components.text_encoder, device=D)
    sync()
    emit("staged", mem=stats())
    return p


def shorter(layer, text_prompts):
    ids, mask = layer.tokenizer(text_prompts, return_mask=True, add_special_tokens=True)
    length = int(mask.sum(1).max())
    assert ids.shape == mask.shape and ids.shape[1] == 512
    assert length > 0 and not mask[:, length:].any()
    width = min(512, ((length + 15) // 16) * 16)
    m = mask[:, :width].to(layer.device)
    y = layer.text_encoder(ids[:, :width].to(layer.device), m)
    y = y.masked_fill(~m.bool().unsqueeze(-1), 0.0)
    y = torch.nn.functional.pad(y, (0, 0, 0, 512 - width))
    return {"prompt_embeds": y.to(layer.output_device)}, width, length


class PendingText:
    """Lives only for one call. Every room takes its own result once."""

    def __init__(self, layer, requests):
        self.requests = requests
        self.done = set()
        self.layer = layer
        self.rows = None

    def evaluate(self):
        texts = list(self.requests.values())
        if len(texts) == 1:
            result, width, longest = shorter(self.layer, texts)
            batch = result["prompt_embeds"]
            lengths = [longest]
        else:
            ids, mask = self.layer.tokenizer(texts, return_mask=True, add_special_tokens=True)
            assert ids.shape == mask.shape == (len(texts), 512)
            lengths = mask.sum(1).tolist()
            # A single short instruction can take the normal independent path.
            # Larger instructions expand the bucket. No extra input truncation.
            longest = max(lengths)
            width = min(512, max(80, ((longest + 15) // 16) * 16))
            assert min(lengths) > 0 and not mask[:, width:].any()
            dev = self.layer.device
            m = mask[:, :width].to(dev)
            y = self.layer.text_encoder(ids[:, :width].to(dev), m)
            y = y.masked_fill(~m.bool().unsqueeze(-1), 0.0)
            batch = torch.nn.functional.pad(y, (0, 0, 0, 512 - width)).to(self.layer.output_device)
        assert batch.shape[:2] == (len(texts), 512)
        self.rows = {r: batch[i : i + 1].clone() for i, r in enumerate(self.requests)}
        emit("detail", status="batch_text", rooms=list(self.requests), lengths=lengths, width=width)

    def get(self, r, text_prompts):
        assert r in self.requests and [self.requests[r]] == list(text_prompts)
        if self.rows is None:
            self.evaluate()
        assert r not in self.done
        self.done.add(r)
        return {"prompt_embeds": self.rows.pop(r)}
