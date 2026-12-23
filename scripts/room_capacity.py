"""Read-only comparison of measured LongLive runs against one GPU or a hypothetical size."""
from __future__ import annotations

import argparse
import csv
import io
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from longlive.calibration import Card, Run, evaluate, ranked


def device(index: int) -> Card:
    row, = csv.reader(io.StringIO(subprocess.check_output([
        "nvidia-smi", f"--id={index}", "--query-gpu=name,memory.total,memory.free",
        "--format=csv,noheader,nounits",
    ], text=True, timeout=5)), skipinitialspace=True)
    name, total, free = row
    return Card(name=name, total_mib=int(total), free_mib=int(free))


def main(argv=None):
    parser = argparse.ArgumentParser(description="按实测整组比较，仅读取，不开房。")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--gpu", type=int, help="只查询指定的本机 GPU 编号")
    source.add_argument("--gib", type=int, help="只假设容量，结果全部需要实机复测")
    parser.add_argument("--budget-mib", type=int, help="给整个生成进程的上限，可小于空闲显存")
    parser.add_argument("--reserve-mib", type=int, default=1024, help="除整卡峰值以外预留的 MiB")
    parser.add_argument("--rooms", type=int, help="只看指定房数，省略时优先列出并发多的组合")
    parser.add_argument("--engine", help="只比较指定生成和传输实现")
    parser.add_argument("--fps", type=int, default=20)
    records = parser.add_mutually_exclusive_group()
    records.add_argument("--data", type=Path, default=ROOT / "results" / "capacity.json")
    records.add_argument("--streaming", action="store_true",
                         help="改用单卡共享模型、两次中途换房、每房一个本机收图端的记录")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.gpu is not None and args.gpu < 0:
        parser.error("请指定一张卡的编号")
    if args.reserve_mib < 0 or (args.budget_mib is not None and args.budget_mib < 0):
        parser.error("预算和预留不能为负数")
    if args.fps < 1 or (args.rooms is not None and args.rooms < 1):
        parser.error("帧率和房数都需要是正数")
    try:
        card = (device(args.gpu) if args.gpu is not None else
                Card(name="待确认的显卡", total_mib=args.gib * 1024, free_mib=args.gib * 1024))
        if args.streaming:
            from scripts.stream_lab.profiles import profiles

            path = ROOT / "results" / "streaming.json"
            rows = profiles(json.loads(path.read_text(encoding="utf-8")))
        else:
            raw = json.loads(args.data.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise ValueError("实验记录应为数组")
            rows = [Run.model_validate(r) for r in raw]
        if len({r.run for r in rows}) != len(rows):
            raise ValueError("实验名重复，请检查输入文件")
        options = ranked([
            evaluate(r, card, budget_mib=args.budget_mib, reserve_mib=args.reserve_mib)
            for r in rows if r.target_fps == args.fps and (not args.engine or args.engine == r.engine)
        ], requested_rooms=args.rooms)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(dict(card=card.model_dump(), reserve_mib=args.reserve_mib,
                              budget_mib=args.budget_mib, options=[
            dict(**o.run.model_dump(), margin_mib=o.margin_mib, verdict=o.verdict) for o in options
        ]), ensure_ascii=False, indent=2))
        return
    if args.streaming:
        print("动态多房实验。每房一个本机收图端，三分钟内替换两次房间。这里只检查整场数据。")
    labels = dict(observed="同型卡有三分钟达标记录", retest_card="换卡需复测",
                  retest_budget="更低预算需复测", short="未满三分钟", tight="显存余量不足", slow="未达流畅或响应目标")
    effective = min(card.free_mib, args.budget_mib if args.budget_mib is not None else card.free_mib)
    print(f"{card.name}，空闲 {card.free_mib / 1024:.2f} GiB，"
          f"本次预算 {effective / 1024:.2f} GiB，另留 {args.reserve_mib} MiB")
    print("房数   每房尺寸     最慢帧率  最长等图   峰值 GiB   余量 MiB   判定和实验名")
    for o in options:
        r = o.run
        print(f"{r.rooms:>3}    {r.width}×{r.height}   {r.slowest_fps:>7.2f}   {r.longest_gap_ms:>4.0f} ms"
              f"   {r.peak_mib / 1024:>7.2f}    {o.margin_mib:>7}   {labels[o.verdict]} · {r.run} ({r.engine})")
    if not options:
        print("没有这个组合的记录，需先测一轮。")
    print("峰值含加载期。余量为本次可用预算减去实测峰值，尚未扣除预留。")
    print("改词达标只表示收到了按新指令计算的帧，不能保证画中主体已经变换。")
    print("只比较同一套模型和传输程序的整组实验。共享模型的结果不能套用到每房独立加载的服务。")


if __name__ == "__main__":
    main()
