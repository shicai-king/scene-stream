"""Convert the isolated replay logs to aggregate statistics, without torch."""

from __future__ import annotations

import argparse
from bisect import bisect_left
from longlive.rooms.admission import PlaybackWindow
from collections import Counter
import json
import math
from pathlib import Path
from statistics import mean, median


def percentile(data, p=95):
    if not data:
        return None
    return sorted(data)[math.ceil(len(data) * p / 100) - 1]


def tidy(data):
    if isinstance(data, dict):
        return {k: tidy(v) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [tidy(v) for v in data]
    return round(data, 3) if isinstance(data, float) else data


def playback_screen(
    trace, start, seconds, target=20, *, history=None, include_depth=True, drain_events=None
):
    """Replay the speed condition only; never infer memory for an untested room.

    A new room needs five seconds of playback before reading rates. Sample
    every second, require three healthy observations, and exclude warmup.
    Older captures don't contain buffer depth. Test only their observable
    rate, gap and prompt conditions, and mark the difference in the summary.
    """

    def depth(r, point):
        history = r.get("depths", ()) if include_depth else ()
        i = bisect_left(history, point, key=lambda row: row[0])
        return history[i - 1][1] if i else 0

    arrivals = {r["session"]: [t for t, _, _ in r["receipts"]] for r in trace["rooms"]}
    revisions = {}
    for r in trace["rooms"]:
        for t, rev, _ in r["receipts"]:
            revisions.setdefault((r["session"], rev), t)
    commands = [
        (e["session"], e["t"], revisions.get((e["session"], e["revision"]), math.inf))
        for e in trace["events"]
        if e["event"] == "change"
    ]
    streak = 0
    summary = Counter()
    for sec in range(5, seconds + 1):
        right = start + sec
        left = right - 5
        active = [r for r in trace["rooms"] if r["opened"] < right <= r["closed"]]
        valid = [r for r in active if arrivals[r["session"]][0] <= left]
        if not valid or len(valid) != len(active):
            summary["settling"] += 1
            if history is not None:
                history.append([sec, "settling", None, None])
            streak = 0
            continue
        fps = []
        gaps = []
        for r in valid:
            times = arrivals[r["session"]]
            batch = times[bisect_left(times, left) : bisect_left(times, right)]
            fps.append(len(batch) / 5)
            gaps.extend((y - x) * 1000 for x, y in zip([left] + batch, batch + [right]))
        ids = {r["session"] for r in valid}
        latencies = [(end - t) * 1000 for s, t, end in commands if s in ids and left <= end < right]
        pending = [(right - t) * 1000 for s, t, end in commands if s in ids and t < right <= end]
        depths = [(r["session"], depth(r, left), depth(r, right)) for r in valid]
        if drain_events is not None:
            drain_events.extend(
                [sec, session, before, after]
                for session, before, after in depths
                if before - after > 12
            )
        w = PlaybackWindow(
            right,
            len(ids),
            5,
            min(fps),
            max(gaps),
            percentile(latencies) or 0,
            max(pending, default=0),
            max(0, *(before - after for _, before, after in depths)),
        )
        if not w.ceiling(target):
            streak = 0
            state = "slow"
        else:
            streak += 1
            state = "recovering" if streak < 3 else "ready"
        summary[state] += 1
        if history is not None:
            history.append([sec, state, w.slowest_fps, w.longest_gap_ms])
    return dict(summary)


def summarize(trace, samples):
    events = trace["events"]
    (start,) = [x for x in events if x["event"] == "start"]
    a = start["t"]
    args = start["config"]
    b = a + args["seconds"]
    assert events[-1]["event"] == "end"
    assert any(e["event"] == "finish" and abs(e["planned"] - b) < 0.1 for e in events)
    rows = []
    latency = []
    missing = []
    all_receipts = {}
    for r in trace["rooms"]:
        key = r["session"]
        receipts = r["receipts"]
        assert receipts, "room never received a frame"
        all_receipts[key] = receipts
        first = receipts[0][0]
        low = max(a, first)
        high = min(b, r["closed"])
        assert low < high
        chunk = [t for t, _, _ in receipts if low <= t < high]
        # Include shortfalls at both edges. Only the first-frame delay is
        # reported separately for rooms created after measurement starts.
        intervals = [(right - left) * 1000 for left, right in zip([low] + chunk, chunk + [high])]
        rows.append(
            dict(
                session=key,
                seat=r["seat"],
                duration=high - low,
                received=len(chunk),
                fps=len(chunk) / (high - low),
                longest_ms=max(intervals),
                gaps_over_250=sum(t > 250 for t in intervals),
                start_ms=(first - r["opened"]) * 1000,
                late_open=r["opened"] >= a,
                received_mib=sum(n for t, _, n in receipts if low <= t < high) / 2**20,
            )
        )
    for e in events:
        if e["event"] != "change":
            continue
        point = next(
            (
                t
                for t, rev, _ in all_receipts[e["session"]]
                if t >= e["t"] and t < b and rev == e["revision"]
            ),
            None,
        )
        if point is None:
            missing.append((e["session"], e["revision"]))
        else:
            latency.append((point - e["t"]) * 1000)
    examples = []
    if trace.get("samples"):
        switch = next(e for e in events if e["event"] == "change" and e["session"] == 2)
        assert switch["prompt"] == 8 and switch["revision"] == 1
        for frame in trace["samples"]:
            t, rev, _ = all_receipts[2][frame["seq"] - 1]
            assert t == frame["time"] and rev == int(frame["offset"] >= 0)
            examples.append(
                dict(
                    offset=frame["offset"],
                    seq=frame["seq"],
                    sha256=frame["sha256"],
                    ms=(t - switch["t"]) * 1000,
                )
            )
    batches = [e for e in events if e["event"] == "batch" and a <= e["t"] < b]
    steady = [e for e in batches if e["changes"] == 0 and len(e["rooms"]) == args["rooms"]]
    start_period = [
        e for e in batches if not e["changes"] and e["t"] < a + 5 * args["seconds"] / 18
    ]
    after_swap = [e for e in batches if e["t"] > a + 5 * args["seconds"] / 18]
    aligned = [e for e in samples if a <= e["t"] <= b]
    assert aligned and batches

    def longest_interval(records):
        return max((b["t"] - a["t"] for a, b in zip(records, records[1:])), default=0.0)

    def stats(items):
        if not items:
            return {"count": 0}
        return dict(
            count=len(items),
            median_ms=median(e["ms"] for e in items),
            # When compression is sequential, pair the two measurements
            # from the same round before taking the median. No schedule gap.
            sequential_work_ms=(
                median(e["ms"] + e["jpeg_ms"] for e in items if "jpeg_ms" in e)
                if not args.get("overlap")
                else None
            ),
            p95_ms=percentile([e["ms"] for e in items]),
            stages_ms={k: median(e["stages"][k] for e in items) for k in items[0]["stages"]},
            jpeg_ms=median(e["jpeg_ms"] for e in items if "jpeg_ms" in e),
        )

    cleaned = [e for e in events if e["event"] == "retire"]
    assert sorted(e["session"] for e in cleaned if e["cleaned"]) == sorted(all_receipts)
    early = [e["ms"] for e in cleaned if e["t"] < b]
    speed_trace = []
    drain_events = []
    speed_checks = playback_screen(
        trace, a, args["seconds"], history=speed_trace, drain_events=drain_events
    )
    return tidy(
        dict(
            config=args,
            allocator_expandable=next(
                (e["expandable_segments"] for e in events if e["event"] == "allocator"), None
            ),
            examples=examples,
            prime_seconds=sum(e["elapsed"] for e in events if e["event"] == "prime"),
            speed_checks=speed_checks,
            receiver_checks=playback_screen(trace, a, args["seconds"], include_depth=False),
            speed_trace=speed_trace,
            drain_events=drain_events,
            engine_load_s=next((e["elapsed"] for e in events if e["event"] == "loaded"), None),
            worker_to_play_s=a - samples[0]["t"] if samples else None,
            depth_observed=all(r.get("depths") for r in trace["rooms"]),
            max_ready_frames=max(
                (v for r in trace["rooms"] for _, v in r.get("depths", [])), default=None
            ),
            streams=rows,
            slowest=min(r["fps"] for r in rows),
            longest_ms=max(r["longest_ms"] for r in rows),
            gaps_over_250=sum(r["gaps_over_250"] for r in rows),
            commands=len(latency) + len(missing),
            missed=missing,
            update_p95_ms=percentile(latency),
            update_median_ms=percentile(latency, 50),
            new_first_ms=[r["start_ms"] for r in rows if r["late_open"]],
            peak_mib=math.ceil(max(e["dev"][0][0] for e in samples)),
            memory_gib=max(e["dev"][0][0] for e in samples) / 1024,
            live_memory_gib=max(e["dev"][0][0] for e in aligned) / 1024,
            host_gib=max(e.get("VmHWM", 0) for e in samples) / 1024,
            busy_pct=mean(e["dev"][0][1] for e in aligned),
            power_w=mean(e["dev"][0][3] for e in aligned),
            samples=len(aligned),
            longest_sample_gap_s=longest_interval(samples),
            longest_live_sample_gap_s=longest_interval(aligned),
            initial_quiet=stats(start_period),
            full_quiet=stats(steady),
            batches=Counter(len(e["rooms"]) for e in batches),
            mixed_age=sum(len({i["position"] for i in e["rooms"]}) > 1 for e in after_swap),
            swaps=sum(e["swaps"] for e in batches),
            cleanups=len(cleaned),
            cleanup_ms=early,
            prompt_ms=latency,
            prefetched=events[-1].get("consumed", 0),
            early_releases=events[-1].get("early_releases", 0),
            torch_peak_mib=events[-1]["memory"][0][1] if events[-1].get("memory") else None,
            torch_reserved_peak_mib=events[-1]["memory"][0][3]
            if events[-1].get("memory")
            else None,
            discarded=events[-1].get("discarded", 0),
            prefetch_ms=[e["ms"] for e in events if e["event"] == "prefetch"],
            changed_batches=stats(
                [e for e in batches if e["changes"] and all(r["position"] for r in e["rooms"])]
            ),
        )
    )


def load(folder, label):
    with (folder / (label + ".metrics")).open() as f:
        samples = [json.loads(line) for line in f]
    return summarize(json.loads((folder / (label + ".json")).read_text()), samples)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("labels", nargs="+")
    args = parser.parse_args()
    print(json.dumps({k: load(args.folder, k) for k in args.labels}, indent=2))
