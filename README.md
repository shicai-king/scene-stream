# ReAnchor · 流式视频生成中的自适应视觉记忆

[换景实验](docs/consistency.md) · [推理优化](docs/inference.md) · [复现实验](experiments/README.md) · [交互演示](demo/README.md) · [English](README.en.md)

**ReAnchor** 让 [LongLive](https://arxiv.org/abs/2509.22622) 在换景后重新选择长期参考画面，减少旧主体反复出现的现象。整个过程在推理时完成，无需重新训练。多路视频可以共享一个模型，各自保留独立的生成历史。

提示词从小丑鱼换成电车，再换成向日葵。电车已经开过街口，为什么小丑鱼又长在了花瓣上？

| 固定开头 | 按画面匹配度更新参考 |
| :---: | :---: |
| ![向日葵左侧又出现了小丑鱼](docs/figures/plain-549.jpg) | ![同一帧以向日葵为主，左下仍有珊瑚状纹理](docs/figures/opening-549.jpg) |

两图来自相同提示词和随机种子 42 的第 549 帧，只改变了长期参考的更新策略。右图在上一次换到电车时已经更新参考，此时仍在收集向日葵的候选画面。[查看判断过程和反例](docs/consistency.md)

## 方法与结果

LongLive 基于 [Wan](https://arxiv.org/abs/2503.20314) 逐段生成视频。它长期保留开头的一小段画面，帮助后续镜头维持一致。这段参考就是视觉锚点。连续换景后，旧锚点也可能把小丑鱼带回来。**ReAnchor** 的名字就来自换景后重新选择锚点的做法。

**短期纠偏与长期参考分开决策。** 换词后，用图文匹配模型 [CLIP](https://arxiv.org/abs/2103.00020) 检查每段末帧。新主体迟迟没出现且播放缓冲充足时，按需调用一次 [Park 等人的残差引导](https://arxiv.org/abs/2611.32820)。另一条规则在多次确认新主体后，选出匹配度最高的一段，更新模型长期保留的参考。两条规则可以单独开关，检查同一画面时共用评分。[控制逻辑](longlive/consistency/control.py) · [参考更新](longlive/consistency/anchor.py)

**共享权重，隔离历史。** 将进度兼容的视频放在一次模型调用里并行计算。每路独立保存文字、随机数状态和历史画面。再把记录画面位置的计算与部分归一化运算合并，减少显存读写。[调度](longlive/inference/scheduling.py) · [注意力计算](longlive/inference/attention.py) · [融合算子](longlive/inference/rotation.py)

| 观察什么 | 对照 | 本项目测得的变化 |
| --- | --- | --- |
| 换词后 2.4 秒，独立评分模型首选新主体 | 两项控制均关 → 均开 | **19/32 → 32/32**，到 7.8 秒为 31/32 → 32/32 |
| 向日葵已被识别，后来又被判成小丑鱼 | 固定开头 → 动态参考，均关闭残差引导 | **8/8 → 0/8**，按每段末帧统计 |
| 双路各生成 12 帧的常规耗时中位数 | 基础合批 → 加入计算优化，均关闭画面控制 | **347.3 → 305.3 毫秒**，减少 12.1% |
| 两路各 393 帧的完整生成时间 | 优化后关闭控制 → 两项控制均开 | **10.65 → 12.24 秒**，增加 15.0% |

以上为单张 A800 80 GB、512 × 288 的记录。画面对照使用 8 个随机种子，各连续换景 4 次。同一条视频内的四次换景互相影响。评分衡量九个候选主体中谁排第一，无法证明背景、运动或身份始终一致。计算耗时另用双路实验测量。真实双路播放 196.85 秒，服务端分别转发 **19.79 和 19.80 帧/秒**，目标为每路 20 帧/秒。[逐帧记录](results/512x288/) · [实验边界](docs/inference.md)

## 快速复算

只需 Python 3.12。脚本从 2,656 条抽帧记录、8,437 条浏览器绘制记录和逐段计时重算表格，并核对上方图片的文件摘要。无需显卡或模型下载。

```bash
git clone https://github.com/shicai-king/ReAnchor.git
cd ReAnchor
python3 experiments/verify.py
```

## 部署与实验

在 Linux 上使用 Python 3.12、uv 0.9.11、Git 和可运行 CUDA 12.8 的 NVIDIA 环境。共享推理以空闲的 A800 80 GB 为实测环境。先从仓库根目录安装固定版本的 Scope 0.2.5 和权重，下载器会核对每个文件。

```bash
bash scripts/prepare_shared_runtime.sh
python3 scripts/download_verified_models.py
python3 scripts/download_verified_models.py --manifest configs/clip.sha256.json
```

**直接跑推理对照**。将 `GPU` 设为可用的物理卡编号。下例在同一张卡上依次测串行、合批、算子融合和画面控制的耗时，结果写入 `cache/stream-lab/out/`。

```bash
GPU=0
LAB_GIB=40 python3 -m experiments.guard "$GPU" "timing-$(date +%s)" \
  latency.py --clip "$PWD/models/clip-vit-base-patch32"
```

**可选的浏览器演示**。安装 Node.js 22.16.0 后，运行以下命令启动双路生成。服务输出 `SOCKET` 路径，按[连接说明](demo/README.md)转到本机浏览器。也可[并排比较两种控制策略](demo/compare/README.md)，或用 `bash scripts/dev_mock.sh` 在没有显卡的机器上查看界面。

```bash
npm --prefix demo ci
npm --prefix demo run build
runtime/hub-env/bin/python -m longlive.serving.shared --gpu "$GPU"
```

## 代码与来源

- [longlive/consistency](longlive/consistency/) 负责换景检查、纠偏和参考更新。[longlive/inference](longlive/inference/) 负责逐段生成、历史管理和计算优化。
- [experiments](experiments/) 提供可重复运行的对照实验。[results](results/README.md) 区分离线回放、真实浏览器播放和历史容量测试。
- [longlive/serving](longlive/serving/) 与 [longlive/rooms](longlive/rooms/) 将引擎接到可选的 [demo](demo/)。[独立进程部署](deploy/README.md) 另有配置。

基础模型、论文方法、实际使用的上游版本和协作者见[来源与署名](THIRD_PARTY_NOTICES.md)。权重需从各自的模型仓库获取。
