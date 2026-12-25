# ReAnchor · Sources and acknowledgments

## Models and methods

[Wan](https://arxiv.org/abs/2503.20314) provides the underlying video model family. [LongLive](https://arxiv.org/abs/2509.22622) introduced the interactive autoregressive generation and cache refresh used here. See the [upstream LongLive repository](https://github.com/NVlabs/LongLive).

The residual direction follows [Park et al., Residual Guidance for Real-Time Interactive Video Generation](https://arxiv.org/abs/2611.32820). ReAnchor combines a conditional trigger, a playout buffer check and a separate update of the long-term reference. The [method description](docs/consistency.md) identifies which decisions are specific to this implementation.

Online checks use [CLIP](https://arxiv.org/abs/2103.00020) with [ViT-B/32 weights](https://huggingface.co/openai/clip-vit-base-patch32/tree/3d74acf9a28c67741b2f4f2ea7635f0aaf6f0268). Offline subject rankings used [SigLIP](https://arxiv.org/abs/2303.15343). Example frames in this repository come from synthetic scene prompts.

## Runtime and weights

The implementation targets [Scope 0.2.5 at commit 2aced4d](https://github.com/daydreamlive/scope/tree/2aced4ded3513a76cd35f0dbfb42fbfbf5e98ab0). See the [license for that revision](https://github.com/daydreamlive/scope/blob/2aced4ded3513a76cd35f0dbfb42fbfbf5e98ab0/LICENSE.md) and [runtime adaptations](docs/compatibility.md). The source and weight downloads are separate.

The [model revisions](configs/models.lock.json), [base file hashes](configs/models.sha256.json), [CLIP manifest](configs/clip.sha256.json) and [source fingerprints](configs/scope-source.sha256.json) identify the assets used by this project. Each upstream repository supplies its own model card and terms.

- [daydreamlive/LongLive-1.3B](https://huggingface.co/daydreamlive/LongLive-1.3B)
- [daydreamlive/Wan2.1-T2V-1.3B](https://huggingface.co/daydreamlive/Wan2.1-T2V-1.3B)
- [daydreamlive/WanVideo_comfy](https://huggingface.co/daydreamlive/WanVideo_comfy)
- [daydreamlive/Autoencoders](https://huggingface.co/daydreamlive/Autoencoders)

Python and JavaScript packages retain their original notices. Dependency versions are in [uv.lock](uv.lock), the pinned Scope lockfile and [demo/package-lock.json](demo/package-lock.json). Image references are in [configs/images.lock.json](configs/images.lock.json).

## Contributors

FZY improved prompt delivery, room status and viewer feedback. yifanpersonal added a persistent room directory and resource reporting. Akana Rika implemented multi-stream viewing, monitoring and capture in the original client. The optional demo retains live comparison, metrics and snapshots.

No project-wide license has been selected. These acknowledgments do not relicense upstream software, model weights or other third-party materials.
