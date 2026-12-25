# ReAnchor · Adaptive Visual Memory for Streaming Video Generation

[中文](README.md) · [Prompt-switch analysis](docs/consistency.md) · [Inference analysis](docs/inference.md) · [Records](results/README.md) · [Contributors and sources](THIRD_PARTY_NOTICES.md)

**ReAnchor** updates the visual reference that [LongLive](https://arxiv.org/abs/2509.22622) retains across prompt changes. It aims to reduce the return of old subjects without retraining. Independent video streams can share one model while keeping their own generation histories.

A clownfish turns into a tram. The next prompt asks for a sunflower. Why does the fish reappear on its petals?

| Fixed opening | Updated long-term reference |
| --- | --- |
| ![A clownfish on the sunflower](docs/figures/plain-549.jpg) | ![A sunflower with some coral-like textures remaining](docs/figures/opening-549.jpg) |

Both frames use seed 42, the same prompt schedule and frame 549. Residual guidance is off on both sides. On the right, the reference changed during the **previous** tram scene. The sunflower reference has yet to be selected.

## Approach

LongLive builds on [Wan](https://arxiv.org/abs/2503.20314) and keeps a short opening segment as a visual anchor. That reference helps a shot stay consistent, but can bring the first subject back after a scene change. ReAnchor selects a new anchor once several frames support the new prompt.

- **When to intervene.** After a prompt switch, [CLIP](https://arxiv.org/abs/2103.00020) ranks the last frame of each new block. A miss can trigger [residual guidance from Park et al.](https://arxiv.org/abs/2611.32820) once, provided all streams have enough frames ready for playout. [Policy](longlive/consistency/policy.py) · [Guidance](longlive/consistency/guidance.py)
- **What to remember.** Collect five candidate blocks. Require at least two wins by a similarity margin of 0.01 or more. Rebuild the opening keys and values from the strongest qualifying block, leaving the recent history intact. [Reference update](longlive/consistency/anchor.py)
- **How to share compute.** Batch compatible streams by their playback deadlines, keep each stream’s history and random state separate, fuse rotary embeddings with part of RMS normalization and pack decoded frames for a single host transfer. [Engine](longlive/inference/engine.py) · [Kernel](longlive/inference/rotation.py)

## Observations

On one A800 80 GB at 512 × 288, eight seeds followed four consecutive prompt switches each. [SigLIP](https://arxiv.org/abs/2303.15343) ranked the requested subject first among nine labels 2.4 seconds after **19/32** switches with both controls off and **32/32** with both on. At 7.8 seconds the counts were 31/32 and 32/32. During the sunflower scene the fish regained first place after a sunflower hit in 8/8 fixed-reference runs and 0/8 adaptive-reference runs, with guidance disabled.

These are block-end rankings on a fixed sequence. Switches within one video are dependent. The metric does not establish identity, motion or background consistency. [Image records](results/512x288/images.csv)

In a separate two-stream test, median ordinary block time fell from **347.3 to 305.3 ms** with the compute optimizations. Enabling both visual controls increased full-run time by **15.0%** over the optimized baseline. Live relay rates over 196.85 seconds were 19.79 and 19.80 frames per second. [Timing records](results/512x288/timing.json) · [Playback](results/512x288/playback.csv)

## Reproduce

Use Python 3.12 to recompute the published aggregates from existing rankings and timings. Full video and offline scoring assets are not bundled.

```bash
git clone https://github.com/shicai-king/ReAnchor.git
cd ReAnchor
python3 experiments/verify.py
```

For a new GPU run, use Linux, Git, uv 0.9.11 and an idle NVIDIA GPU compatible with the pinned CUDA 12.8 stack. Set `GPU` to an authorized physical device index. The 40 GiB budget below was tested on an A800 80 GB.

```bash
bash scripts/prepare_shared_runtime.sh
python3 scripts/download_verified_models.py
python3 scripts/download_verified_models.py --manifest configs/clip.sha256.json
GPU=0
LABEL="timing-$(date +%s)"
LAB_GIB=40 python3 -m experiments.guard "$GPU" "$LABEL" latency.py \
  --clip "$PWD/models/clip-vit-base-patch32"
python3 experiments/verify.py --timing-dir "cache/stream-lab/out/$LABEL"
```

For an optional two-stream demo with Node.js 22.16.0, run the following after setup.

```bash
npm --prefix demo ci
npm --prefix demo run build
runtime/hub-env/bin/python -m longlive.serving.shared --gpu "$GPU"
```

Copy the printed `SOCKET=…` line into a local terminal. Forward the socket using `ssh -NT -o ExitOnForwardFailure=yes -L "127.0.0.1:18788:$SOCKET" user@host` and open [localhost](http://127.0.0.1:18788/). Keep access private. Stop the server with Ctrl+C to release its GPU. The [experiment guide](experiments/README.md) also covers the matched four-way replay and the independent multi-stream benchmark.
