"""LongLive 算法课的数值练习。只依赖 Python 3.10+ 标准库，无需显卡或联网。

运行 python3 longlive_math_lab.py。如果附近有 v1-algorithms.json，也核对历史记录。
前三项为小算例。这里没有生成模型，不能用运行时长推算显卡速度。
"""
import argparse
import json
import math
import random
import statistics
from pathlib import Path


def shift(u, factor=5):
    """将噪声与上次估计的比例从 u : (1-u) 改成 factor*u : (1-u)。"""
    return factor * u / (1 + (factor - 1) * u)


def nearest(label):
    """给定传给模型的时间步，查出实际混合时的噪声比例。"""
    grid = (shift(i / 1000) for i in range(1000, 0, -1))
    return min(grid, key=lambda s: abs(1000 * s - label))


def predict_clean(noisy, s, velocity):
    return noisy - s * velocity


def flow_demo():
    clean, noise, s = 2.0, -1.0, 0.75
    noisy = (1 - s) * clean + s * noise
    exact_v = noise - clean
    for error in (-0.4, 0.0, 0.4):
        estimate = predict_clean(noisy, s, exact_v + error)
        assert math.isclose(estimate - clean, -s * error, abs_tol=1e-12)
        print(f"速度偏差 {error:+.1f}，干净值估计 {estimate:.2f}，误差 {estimate-clean:+.2f}")
    print("每次去噪，甲直接用配置值，乙先换算再取整。")
    print("甲时间步  甲噪声比例      乙取整前  乙时间步  乙噪声比例")
    for n in (1000, 750, 500, 250):
        warped = shift(n / 1000)
        label = round(warped * 1000)
        print(f"{n:>6}    {nearest(n):9.4%}    {warped*1000:9.3f}   {label:>5}    {nearest(label):9.4%}")


def rotate(x, pos):
    """只保留二维、单频率的时间旋转。真实模型还对高度和宽度编码。"""
    a, b = x
    c, s = math.cos(pos * 0.07), math.sin(pos * 0.07)
    return a * c - b * s, a * s + b * c


def dot(q, k):
    return sum(x * y for x, y in zip(q, k, strict=True))


def attention(q, keys, values):
    """一个头的一行。每个值只取一个通道，便于看清分母。"""
    logits = [dot(q, k) / math.sqrt(len(q)) for k in keys]
    top = max(logits)
    weights = [math.exp(x - top) for x in logits]
    return dot(weights, values) / sum(weights)


def tiled_attention(q, keys, values, width=3):
    """同样的一行，分块读键和值。最大值升高时，先换算旧的分子和分母。"""
    top = -math.inf
    numerator = denominator = 0.0
    for i in range(0, len(keys), width):
        logits = [dot(q, k) / math.sqrt(len(q)) for k in keys[i:i + width]]
        new_top = max(top, max(logits))
        scale = math.exp(top - new_top)
        weights = [math.exp(x - new_top) for x in logits]
        numerator = numerator * scale + dot(weights, values[i:i + width])
        denominator = denominator * scale + sum(weights)
        top = new_top
    return numerator / denominator


def recache(history, anchors, query_count, *, remove_anchors=False, reset_pos=False):
    """三层玩具网络。历史输入 183..191，每层的开头三个键值固定为 0..2。

    每个时间位置只代表一个小块。真实系统每个位置有几百个小块。
    每层除注意力之外的计算都逐位置进行，新文字用常数偏移代替。
    """
    if query_count not in (6, 9):
        raise ValueError("只比较六行和九行")
    states = history[-query_count:]
    positions = range(192 - query_count, 192)
    for layer, fixed in enumerate(anchors):
        kv = list(fixed)
        if remove_anchors:
            kv.clear()  # 故意构造反例。删去三列会同时改变分子和分母。
        for p, (a, b) in zip(range(186, 192), states[-6:], strict=True):
            key = rotate((b, -a), p if not reset_pos else p - 183)
            kv.append((key, a - 0.25 * b))
        keys, values = zip(*kv)
        updated = []
        for p, (a, b) in zip(positions, states, strict=True):
            q = rotate((a, b), p if not reset_pos else p - 183)
            y = attention(q, keys, values)
            for width in (1, 3, 5, 9):
                tiled = tiled_attention(q, keys, values, width)
                assert math.isclose(y, tiled, abs_tol=1e-12)
            updated.append((a + 0.3 * y, b + math.tanh(y + 0.1 * layer)))
        states = updated
    return [a for a, _ in states[-6:]]


def cache_demo(trials=64):
    keys, values = [(1,)] * 9, [1] * 3 + [0] * 6
    print("给 191 算结果，开头三帧的值为 1，最近六帧为 0，权重相同。")
    print(f"跳过 183 至 185 三行仍得 {attention((0,), keys, values):.4f}，"
          f"再误删开头三列得到 {attention((0,), keys[3:], values[3:]):.4f}。")
    rng = random.Random(42)

    def pair():
        return rng.uniform(-1, 1), rng.uniform(-1, 1)

    diffs = [[], [], []]
    for _ in range(trials):
        history = [pair() for _ in range(9)]
        anchors = [[(rotate(pair(), p), rng.uniform(-1, 1)) for p in range(3)]
                   for _ in range(3)]
        baseline = recache(history, anchors, 9)
        for row, kwargs in zip(diffs, ({}, {"remove_anchors": True}, {"reset_pos": True}), strict=True):
            other = recache(history, anchors, 6, **kwargs)
            row.append(max(abs(a - b) for a, b in zip(baseline, other, strict=True)))
    assert max(diffs[0]) < 1e-12
    assert min(diffs[1]) > 1e-8 and min(diffs[2]) > 1e-8
    print(f"三层小网络，共 {trials} 组随机输入。先对每组保留的六行取最大绝对偏差")
    for label, row in zip(("只跳过三行", "误删前三列", "重置近期位置"), diffs, strict=True):
        print(f"{label}，偏差中位数 {statistics.median(row):.6f}，最大 {max(row):.6f}")
    print("对每一行，分块大小取 1、3、5、9，与完整计算的差均在 1e-12 内。")


def kv_bytes(width, height, rooms, window):
    """仅计算自注意力与交叉注意力的键值存储量。"""
    if width % 16 or height % 16 or min(width, height, rooms, window) <= 0:
        raise ValueError("宽高需为 16 的正整数倍，房间数和窗口长需为正")
    patches = width // 16 * (height // 16)
    per_token = 2 * 30 * rooms * 1536 * 2
    return window * patches * per_token, 512 * per_token


def dmd_demo():
    """比较同一点的两个导数。把这一轮估出的方向 g 当常数。"""
    z, teacher, critic = 0.4, 0.8, 0.5
    g = (critic - teacher) / abs(z - teacher)
    target = z - g

    def slope(loss, dx=1e-5):
        return (loss(z + dx) - loss(z - dx)) / (2 * dx)

    correct = slope(lambda x: 0.5 * (x - target) ** 2)
    cancelled = slope(lambda x: 0.5 * (x - (x - g)) ** 2)
    assert math.isclose(correct, g, abs_tol=1e-9) and abs(cancelled) < 1e-9
    print(f"固定目标 {target:.3f} 后，损失的斜率为 {correct:.3f}，更新到 {z-0.1*g:.3f}")
    print(f"让目标也随输入动，损失的斜率变成 {cancelled:.3f}")


def records(data):
    """根据逐例摘要复算统计。网络、显卡和生成模型均不参与。"""
    clips = data["clips"]
    assert len({(q["scene"], q["seed"]) for q in clips}) == len(clips) == 18
    if scores := data["trace"].get("fishScores"):
        fish = next(q for q in clips if (q["scene"], q["seed"]) == (1, 42))
        for title, path in (("甲", "stock"), ("乙", "mapped")):
            avg = statistics.mean(scores[path])
            assert abs(avg - fish[path]["photo"]) < 0.0001
            print(f"小丑鱼{title}，第 74 帧 {scores[path][2]:.2f}，六帧平均 {avg:.2f}")
    for path in ("stock", "half2", "half3", "mapped"):
        tag = "、".join(map(str, data["schedule"][path]["labels"]))
        for key in ("photo", "motion"):
            vals = [clip[path][key] for clip in clips]
            wins = sum(x > c["stock"][key] for x, c in zip(vals, clips, strict=True))
            avg = statistics.mean(vals)
            assert abs(avg - data["schedule"][path][key]) < 1e-5
            assert wins == data["schedule"][path][key + "Up"]
            metric = "抽帧评分" if key == "photo" else "四帧位移"
            delta = "（基准）" if path == "stock" else f"  高于基准 {wins} / 18"
            print(f"{tag}  {metric}均值 {avg:.4f}{delta}")
    for name, key in (("完整解码", "wan"), ("轻量解码", "tae")):
        rows = [d[key] for d in data["decoders"]]
        for record in rows:
            assert abs(statistics.mean(record["ms"]) - record["mean"]) < 1e-4
            assert abs(record["absSum"] / (141 * 224 * 384 * 3) - record["mae"]) < 1e-6
        print(f"{name}，三段抽帧评分均值 {statistics.mean(r['mean'] for r in rows):.4f}")
    for label, key in (("逐房算九行", "base"), ("仅合批", "batch"),
                       ("仅跳行", "skip"), ("合批并跳行", "both")):
        probe = data["probe"][key]
        medians = [statistics.median(t[i] for t in probe["times"]) for i in (1, 2)]
        assert abs(medians[0] - probe["prep"]) < 0.00051
        assert abs(medians[1] - probe["full"]) < 0.00051
        print(f"{label}，七个五房换词组的中位数，准备 {medians[0]:.3f}，整轮 {medians[1]:.3f} 毫秒")
    a, b = (data["probe"][key]["meanMs"] for key in ("baseline18", "recalc18"))
    print(f"另一组带接收端的对照，平均计算省 {a['compute']-b['compute']:.2f} 毫秒，"
          f"首张新图平均早到 {a['received']-b['received']:.2f} 毫秒")
    case = data["trace"]["case"]
    total = sum(case[k] for k in ("command", "wait", "compute", "after", "wire"))
    assert abs(total - case["received"]) < 0.001
    print(f"第 766 帧收到时间 {total/1000:.5f} 秒")
    base, fast = (data["steps"][k] for k in ("scope4", "simple2"))
    print(f"双房总加速 {base['total']/fast['total']:.3f} 倍，单独去噪的理论上限 "
          f"{base['total']/(base['total']-base['denoise']):.3f} 倍")
    runs = data["flags"]
    selected = [i for i in range(80) if all(run[i][0] for run in runs)]
    assert len(selected) == 63
    for method, name, series in zip(data["guide"]["flagOrder"], data["guide"]["policy"], runs,
                                    strict=True):
        for idx, metric in ((1, "early"), (2, "late")):
            counts = [0] * 4
            for baseline, variant in zip(runs[0], series, strict=True):
                counts[2 * baseline[idx] + variant[idx]] += 1
            summary = data["cohorts"][method]
            assert counts == summary[metric + "Paired"] and sum(counts) == 80
            assert sum(series[i][idx] for i in selected) == summary[metric + "Matched"]
            phase = "早期" if idx == 1 else "后期"
            print(f"{name}  {phase}，都未中 / 新增 / 丢失 / 都命中  {counts}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--room-count", type=int, default=6)
    parser.add_argument("--window", type=int, choices=(6, 9, 12), default=9)
    parser.add_argument("--stats", type=Path, help="逐例数据文件 v1-algorithms.json")
    parser.add_argument("--part", choices=("all", "flow", "cache", "train", "stats"), default="all")
    args = parser.parse_args()
    if args.room_count < 1:
        parser.error("房间数至少为 1")
    if args.part in ("all", "flow"):
        flow_demo()
    if args.part in ("all", "cache"):
        cache_demo()
        video, text = kv_bytes(384, 224, args.room_count, args.window)
        print(f"{args.room_count} 房、{args.window} 个时间位置，视频 {video/2**30:.4f} GiB，"
              f"文字 {text/2**30:.4f} GiB，仅这两项缓存")
    if args.part in ("all", "train"):
        dmd_demo()
    if args.part in ("all", "stats"):
        folder = Path(__file__).resolve().parent
        filename = "v1-algorithms.json"
        candidates = [folder / filename, folder.parent / "results" / filename]
        path = args.stats or next((p for p in candidates if p.is_file()), None)
        if path:
            records(json.loads(path.read_text(encoding="utf-8")))
        elif args.part == "stats":
            parser.error("请把数据文件和脚本放在同一目录，或用 --stats 指定路径")
        else:
            print("若要复算历史记录，请下载 v1-algorithms.json 放在脚本旁边。")


if __name__ == "__main__":
    main()
