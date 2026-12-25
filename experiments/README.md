[Scene Stream](../README.md) / 复现实验

# 从已有记录复算，或在自己的卡上重跑

以下命令都在仓库根目录运行。先选想回答的问题，同一张表只比较相同输入、分辨率和计时边界的运行。

## 无显卡 · 核对公开结果

```bash
python3 experiments/verify.py
```

只需 Python 3.12 标准库。脚本逐行读取[已公开的记录](../results/512x288/)，数据缺失、重复、时间对不上或示例图文件摘要不同都会报错。

| 输出项 | 如何理解 |
| --- | --- |
| `subject_hits` | 每种策略在换词后 2.4 和 7.8 秒命中新主体的次数，分母各为 32 |
| `by_target` | 按场景分开统计。`reached` 为新主体至少排第一一次，`fish_return` 为此后又有小丑鱼排第一的换景数 |
| `identical_before_first_update` | 第一次换景的前五段末帧，按种子一一比较原图摘要 |
| `first_reference` | 用种子 42 的五张 CLIP 评分重放一次参考选择 |
| `regular_ms` | 双路常规段耗时中位数，每个配置共 52 次 |
| `trials` | 两次完整用时、看图次数、每次看图中位耗时和像素摘要匹配数 |
| `server_fps`、`browser_frames` | 各路服务端转发速度及浏览器绘制样本总数 |

这一步复算已有排名。原始视频全集、全部 JPEG 和离线评分模型的完整运行环境未随仓库发布。能在本地验证的是记录内部的一致性、统计和四张示例图，无法仅凭这些文件独立重跑所有图片的识别。

## 有显卡 · 生成四组换景对照

按[安装步骤](../README.md#部署与实验)准备模型和运行环境。设置有使用权且空闲的物理卡编号。下面的示例匹配实测使用的 A800 80 GB 环境。

```bash
GPU=0
export LAB_GIB=40
CLIP_DIR="$PWD/models/clip-vit-base-patch32"
LABEL="switch-$(date +%s)"
python3 -m experiments.guard "$GPU" "$LABEL" switch_ablation.py \
  --clip "$CLIP_DIR" --seeds 42 43 44 45 46 47 48 49
```

[启动器](guard.py)先检查设备空闲情况，只管理自己启动的子进程。`LAB_GIB` 是这次运行允许使用的显存预算，PyTorch 分配上限另减 1 GiB。它不能模拟其他型号显卡的计算速度。每次使用新标签，配置和输出保存在 `cache/stream-lab/` 下。

[换景脚本](switch_ablation.py)固定每秒 20 帧的播放时间轴，生成时不限速。四组同时运行，每组 512 × 288。它们按同一顺序从小丑鱼切到电车、向日葵、红狐、海龟。`plain` 关闭两项控制，`residual` 只纠偏，`opening` 只更新参考，`both` 同时使用。每次允许纠偏时，待播余量固定传入 36 帧。

每个种子在 `cache/stream-lab/out/$LABEL/` 下有独立目录，含运行记录 `run.json` 及换景后的段末图片。文件名如 `3-549.jpg` 表示第三组动态参考的第 549 帧。种子 42 额外保存四路 JPEG 帧序列。新运行得到的是待评图片和控制决策。若自行评分，请固定并记录候选描述、模型版本和图像预处理，再比较[原实验](../docs/consistency.md)。

## 有显卡 · 分解每一步耗时

```bash
GPU=0
LABEL="timing-$(date +%s)"
LAB_GIB=40 python3 -m experiments.guard "$GPU" "$LABEL" latency.py \
  --clip "$PWD/models/clip-vit-base-patch32"
python3 experiments/verify.py --timing-dir "cache/stream-lab/out/$LABEL"
```

[计时脚本](latency.py)预热后按正反顺序各测八种配置。最后一条命令用同一套统计方法分析新跑的 16 个文件，允许新设备产生不同耗时和像素匹配数。`regular_saving_percent` 比较关闭画面控制时的基础合批与优化合批。`full_run_extra_percent` 比较优化合批开关两项画面控制的完整用时。[实验解释](../docs/inference.md)

## 有显卡 · 回放多路并发

这个实验在本机模拟播放节奏，测每路何时收到 JPEG。它不启动网页，也不启用两项换景控制。以下配置对应历史记录 `native8a` 的主要开关。

```bash
GPU=0
LABEL="streams-$(date +%s)"
LAB_GIB=40 python3 -m experiments.guard "$GPU" "$LABEL" benchmark.py \
  --rooms 8 --seconds 180 --policy steady --prime --fused --packed \
  --normalize --overlap --native-jpeg --sample
python3 -m experiments.summarize cache/stream-lab/out "$LABEL"
```

[回放器](benchmark.py)在 50 和 120 秒重开最后一路，其他路按固定时刻换词。比较时使用最慢一路的接收速度、超过 250 毫秒的间隔数、显存峰值和新会话首帧等待。`--overlap` 允许编码和生成并行，`--native-jpeg` 使用 TorchVision 编码。`--prefetch` 尝试提前准备文字。旧实验开关见 [streaming.json](../results/streaming.json) 的 `runs.<名称>.config`。

显存预算比较可以直接读取记录。下面的例子查询 16 GiB 假设下有哪些历史配置值得实测，结果仅用于筛选。

```bash
uv sync --frozen
uv run --frozen python scripts/room_capacity.py --streaming --gib 16
```

## 代码入口

- [单项数值对照](compare.py) 与 [跨房间状态检查](probe.py) 检查优化前后的像素和会话隔离。
- [仅切一次场景](switch_study.py) 和 [长期参考消融](anchor_study.py) 用于分辨残差计算、历史保留与参考更新各自的影响。消融指保留其他条件，每次只开关少数机制。
- [软件测试和交互演示](../demo/README.md) 有独立步骤，模拟画面不参与性能结论。
