[Scene Stream](../README.md) / 实验记录

# 如何核对实验结果

**512 × 288** 的四组对照、双路计时和真实浏览器播放是三次独立实验。它们使用相同分辨率，但计时和负载不同。先在仓库根目录运行 `python3 experiments/verify.py`，再按下表查阅记录。

| 文件 | 包含什么 | 可以验证什么 |
| --- | --- | --- |
| [summary.json](512x288/summary.json) | 环境、随机种子、控制事件、汇总与评分范围 | 哪些配置放在一起比较 |
| [images.csv](512x288/images.csv) | 8 个种子 × 4 种策略 × 83 张段末图的排名和 JPEG 摘要 | 换景命中、旧主体回返、首次更新前的配对 |
| [clip-five.json](512x288/clip-five.json) | 种子 42 第一次换景的五次 CLIP 评分 | 为什么第 249 帧所在的片段被选中 |
| [timing.json](512x288/timing.json) | 八种配置的两轮计时、阶段用时和未压缩像素摘要 | 合批、算子优化与画面控制开销 |
| [playback.csv](512x288/playback.csv) | 单路与双路浏览器的 8,437 条绘制记录 | 相邻绘制间隔和帧号缺失 |
| [live-samples.json](512x288/live-samples.json) | 19 次设备和各路队列采样 | 运行时显存读数、检查次数变化，无法捕捉所有峰值 |

## 早期独立实验

| 记录 | 范围 |
| --- | --- |
| [streaming.json](streaming.json) | 384 × 224，本机接收端的 15 组并发回放，含中途重开、速度、显存和算子一致性检查 |
| [capacity.json](capacity.json) 与 [capacity-lifecycle.json](capacity-lifecycle.json) | 不同资源预算下的容量与会话变化，配合 [room_capacity.py](../scripts/room_capacity.py) 使用 |
| [numerics.json](numerics.json) 与 [latency-breakdown.json](latency-breakdown.json) | 噪声时间步、解码、六路检查频率对照及 80 次换词的耗时拆分 |
| [switch-caption-audit.json](switch-caption-audit.json) 与 [switch-review.json](switch-review.json) | 海龟换景的候选描述敏感性，区分主体、背景和旧物残留 |
| [anchor-review.json](anchor-review.json) | 长期参考的候选窗口、评分与替换时机 |
| [validation.md](validation.md) | 两张卡、独立 Scope 进程的历史部署与故障恢复观察。共享进程不能沿用此故障隔离结论 |

这些文件使用合成提示词。完整视频、用户输入、原始运行目录和权重不在仓库内。新实验的未整理输出保存在忽略目录 `cache/stream-lab/out/` 或 `results/raw/`。

## 六路检查频率对照

六条 384 × 224 的视频在一张 A800 80 GB 上运行，每种策略 180 秒。两种策略都用图文匹配模型判断是否需要纠偏。频繁检查对每路的每段末帧打分。按需检查只在换词之后看少量末帧。

| 统计项 | 频繁检查 `fall18` | 按需检查 `ffocus18` |
| --- | ---: | ---: |
| 额外送检图片 | 1,764 | 122 |
| 看图进程累计 CPU 时间 | 413.10 秒 | 42.40 秒 |
| 实际纠偏次数 | 50 | 29 |
| 整卡显存峰值 | 20.86 GiB | 20.86 GiB |
| 最慢一路接收帧/秒 | 19.19 | 19.86 |
| 约 2.5 秒后识别出目标 | 58/80 | 56/80 |
| 约 5 秒后识别出目标 | 72/80 | 76/80 |

送检图片数减少 **93.08%**。累计 CPU 时间把多个核心的工作时间相加，可以超过实验时长。两次运行的换词执行时刻和画面不同，接收速度的小幅变化不足以证明加了检查就更快。这个比例不能用于当前的双路动态参考，它还要为每次参考更新收集候选。
