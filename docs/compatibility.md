# ReAnchor and Scope compatibility

- Scope release: **0.2.5**.
- Source commit: `2aced4ded3513a76cd35f0dbfb42fbfbf5e98ab0`.
- Official image: `ghcr.io/daydreamlive/scope@sha256:3bed0bf78d7a6cf6b467912c9985eebf7d5479d0401cbbc5f07ed8f58ce9dfef`.
- Upstream stack: Python 3.12.8, Torch 2.9.1 / CUDA 12.8, flash-attn 2.8.3.
- Model revisions: `configs/models.lock.json`; exact 16-file sizes and official SHA-256 values: `configs/models.sha256.json`.
- Total declared model assets: 17,306,975,523 bytes, excluding images and Python packages.

## Checked against pinned source

- Async load: `POST /api/v1/pipeline/load`, then poll `GET /api/v1/pipeline/status`.
- Load uses **`base_seed`**, not the older documentation's `seed` example.
- Upstream offer: `POST /api/v1/webrtc/offer`; response includes `sessionId`, `type`, `sdp`.
- The hub creates an ordered `parameters` channel and recvonly video transceiver before offering. It waits for local ICE gathering and sends the complete SDP.
- `initialParameters` includes pipeline_ids, an explicit pipeline → video sink graph, input_mode=text, prompts, manage_cache, and denoising_step_list. Later prompt messages are `{"prompts":[{"text":"...","weight":1.0}]}`.
- The graph has no input source. Its explicit sink selects `SinkOutputTrack`, which reads generated frames without a camera track. In this pinned release, the legacy `VideoProcessingTrack.recv()` stops when no incoming/external input is active; omitting the graph can therefore produce GPU batches without sending video to a receive-only peer.
- `DELETE /api/v1/webrtc/offer/{session_id}` exists in this release. It is used for connection cleanup but is not treated as proof of complete model-state reset.
- Each offer gets a separate FrameProcessor; multiple viewer offers to one Scope process are not assumed to share one output. This project uses one upstream peer per room.

## Controlled compatibility layer

`deploy/scope_bootstrap.py` makes the following narrowly scoped adaptations before starting the application:

1. Replaces create_rtc_config with an empty ICE-server list. Internal Docker peers do not contact the upstream default Google STUN or optional TURN services.
2. Wraps PipelineProcessor._track_output_batch to print raw frame count and batch timing JSON. Scope's clamped playback FPS is not used as the raw generation-rate measure.

3. For a child started with `LONGLIVE_CHILD_GENERATION`, installs the project's `deploy/handoff.py` middleware in the single-process FastAPI app. This relies on the pinned `scope.server.app:app`, `/api/v1/pipeline/load`, `/api/v1/pipeline/status` and `/api/v1/webrtc/offer`. The `x-longlive-prepare`, `x-longlive-ticket`, `x-longlive-check`, `x-longlive-verified` and `x-longlive-claim` headers are private project additions on that internal connection. They must stay off public endpoints and logs. Servers without the extension never grant the optimization. Only enable `reuse_clean_process` with a dedicated local supervisor and a single trusted hub. The ticket is conditional on no intervening use and expires on the hub after two minutes. The child must accept the ticket exactly once. A failed proof quarantines the slot. Rebuild the worker image when changing this middleware.

Set `DISABLE_SAGEATTENTION=1` for the initial A800 validation to use Flash Attention 2. Use BF16 diffusion with `quantization: null`; no assumption that Hopper FP8 throughput applies to Ampere. Driver/CUDA compatibility and actual kernels must be tested in the target environment; the project does not modify host drivers.

For the shared-disk runtime variant, the pinned upstream environment is installed with `uv sync --frozen --no-dev --no-install-package sageattention`. SageAttention is explicitly excluded because it is disabled for this configuration; Flash Attention 2 remains pinned. This is a documented departure from installing every upstream dependency. Runtime uses `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` after model hash verification; optional kernel downloads cannot silently add unpinned artifacts at startup.

## Shared-model inference

The [inference engine](../longlive/inference/engine.py) and the [model loader](../longlive/inference/scope_model.py) use the internals of this specific Scope revision. The engine checks the three-frame block size, nine-frame local attention window and global sink setting. The [demo worker](../longlive/serving/worker.py) and [benchmarks](../experiments/README.md) call it directly. This path uses local sockets, with no external Scope HTTP server.

The [observer](../longlive/consistency/observer.py) loads seven [fixed CLIP assets](../configs/clip.sha256.json) on the CPU. These are separate from the 16 base files. A single process may host several streams, but every stream has its own prompt state, random state, decoder history and attention history.

The benchmarks expose more settings than the browser demo. The benchmark can record CUDA graphs to reuse a fixed sequence of operations, trading persistent allocations for lower launch overhead. Reference updates and residual guidance require eager execution. See the [exact switch and latency commands](../experiments/README.md).

With `--release-text`, the generator discards its previous text cross-attention cache before processing a different ordered set of sessions or prompts. Self-attention history and decoder state remain bound to each room. The old cache would otherwise survive during the refresh and allocation of its replacement.

## Sources

- [Pinned source and Dockerfile](https://github.com/daydreamlive/scope/tree/2aced4ded3513a76cd35f0dbfb42fbfbf5e98ab0)
- [WebRTC implementation](https://github.com/daydreamlive/scope/blob/2aced4ded3513a76cd35f0dbfb42fbfbf5e98ab0/src/scope/server/webrtc.py)
- [Pipeline throughput accounting](https://github.com/daydreamlive/scope/blob/2aced4ded3513a76cd35f0dbfb42fbfbf5e98ab0/src/scope/server/pipeline_processor.py)

See [experiment records](../results/README.md) for shared inference and [independent worker validation](../results/validation.md) for the separate WebRTC deployment.
