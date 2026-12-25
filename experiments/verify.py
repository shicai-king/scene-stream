"""Recompute the 512 × 288 ablation and playback results using only Python's standard library."""

import argparse
import csv
import hashlib
import json
from pathlib import Path
from statistics import mean, median

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "results/512x288"


def check(condition, item):
    if not condition:
        raise ValueError(f"Measurement mismatch: {item}")


def table(name):
    with (DATA / name).open(newline="", encoding="utf-8-sig") as source:
        reader = csv.reader(source)
        next(reader)
        return list(reader)


def verify_playback(summary):
    rows = table("playback.csv")
    total = 0
    rates = {}
    for group, label in (("single", "single"), ("paired", "two")):
        for entry in summary[group]:
            key = [label, entry["room"]]
            samples = [r for r in rows if r[:2] == key]
            frames = [int(r[2]) for r in samples]
            gaps = [float(r[4]) for r in samples[1:]]
            times = [float(r[3]) for r in samples]
            check(frames == sorted(set(frames)), key)
            check(all(round(b - a, 1) == gap for a, b, gap in zip(times, times[1:], gaps)), key)
            check([frames[0], frames[-1]] == [entry["first"], entry["last"]], key)
            check(len(frames) == entry["drawn"], key)
            check(frames[-1] - frames[0] + 1 - len(frames) == entry["missing"], key)
            check(max(gaps) == entry["longest_browser_gap_ms"], key)
            check(sum(g > 250 for g in gaps) == entry["browser_gaps_over_250ms"], key)
            # Server endpoints and browser endpoints use different clocks.
            rate = entry["relay_frames"] / entry["elapsed_seconds_server"]
            check(abs(rate - entry["relay_rate"]) < 0.001, key)
            rates["/".join(key)] = round(rate, 2)
            total += len(frames)
    check(total == len(rows), "browser sample total")
    samples = json.loads((DATA / "live-samples.json").read_text())
    check(len(samples) == summary["samples"]["n"], "device sample count")
    check(sorted({s["gib"] for s in samples}) == summary["samples"]["sampled_gib"], "device memory")
    for field, expected in summary["samples"]["deltas"].items():
        changes = [sum(room[field] for room in samples[i]["rows"]) for i in (0, -1)]
        check(changes[1] - changes[0] == expected, field)
    return dict(browser_frames=total, server_fps=rates)


# The first block returns nine frames, each subsequent block returns twelve.
# The image table contains the last complete block of each interval of 12.
CUES = (("电车", 202), ("向日葵", 502), ("红狐", 802), ("海龟", 1006))
MODES = ("plain", "residual", "opening", "both")


def paired_switches(rows, seeds):
    """Count one return at most per transition, conditional on ever hitting the new subject."""
    grid = {}
    for seed, mode, target, frame, elapsed, winner, hit, _, digest in rows:
        key = (int(seed), mode, int(frame))
        check(key not in grid, f"duplicate image {key}")
        check(hit in ("0", "1") and int(hit) == (target == winner), key)
        check(len(digest) == 64 and all(c in "0123456789abcdef" for c in digest), key)
        grid[key] = (target, float(elapsed), winner, digest)

    blocks = list(range(213, 1201, 12))
    expected = {(seed, mode, frame) for seed in seeds for mode in MODES for frame in blocks}
    check(grid.keys() == expected, "incomplete or unexpected image grid")
    result = {}
    for mode in MODES:
        result[mode] = {}
        for index, (target, start) in enumerate(CUES):
            stop = CUES[index + 1][1] if index + 1 < len(CUES) else 1201
            reached = returned = early = late = 0
            for seed in seeds:
                found = back = False
                for end in range(start + 11, stop, 12):
                    name, seconds, winner, _ = grid[seed, mode, end]
                    check((name, seconds) == (target, (end - start + 1) / 20), (seed, mode, end))
                    if found and winner == "小丑鱼":
                        back = True
                    if winner == target:
                        found = True
                        early += seconds == 2.4
                        late += seconds == 7.8
                reached += found
                returned += back
            result[mode][target] = dict(early=early, late=late, reached=reached, fish_return=returned)

    # No earlier reference can differ at the first switch. Check every sampled
    # JPEG through the decision block in the two comparisons that isolate it.
    pairs = [("plain", "opening"), ("residual", "both")]
    counts = {}
    for left, right in pairs:
        same = sum(
            grid[seed, left, frame][-1] == grid[seed, right, frame][-1]
            for seed in seeds for frame in blocks[:5]
        )
        check(same == 5 * len(seeds), f"first reference decision {left}/{right}")
        counts[f"{left}/{right}"] = same
    return result, counts


def verify_switches(study):
    images = table("images.csv")
    check(len(images) == study["n_jpegs"], "image count")
    check(study["seeds"] == list(range(42, 50)), "fixed seeds")
    by_target, identical = paired_switches(images, study["seeds"])
    scores = {}
    for item in study["scores"]:
        mode = item["mode"]
        grouped = list(by_target[mode].values())
        hits = [sum(g[k] for g in grouped) for k in ("early", "late")]
        check(hits == [item["early"], item["late"]], mode)
        check([g["early"] for g in grouped] == item["by_target"], mode)
        scores[mode] = hits
    check(set(scores) == set(MODES), "switch modes")
    for name in ("plain-249", "residual-249", "plain-549", "opening-549"):
        mode, frame = name.split("-")
        row, = [r for r in images if (r[0], r[1], r[3]) == ("42", mode, frame)]
        jpeg = ROOT / "docs/figures" / (name + ".jpg")
        check(hashlib.sha256(jpeg.read_bytes()).hexdigest() == row[-1], name)

    first = json.loads((DATA / "clip-five.json").read_text())["frames"]
    candidates = {}
    for frame in range(213, 262, 12):
        values = first[str(frame)]
        tram = values["电车"]
        if tram - max(v for k, v in values.items() if k != "电车") >= 0.01:
            candidates[frame] = tram
    check(len(candidates) >= 2, "first reference votes")
    best = max(candidates, key=candidates.get)
    both = next(item for item in study["scores"] if item["mode"] == "both")
    check([42, 261, False, 262, best, 1] in both["events"], "first reference update")
    return dict(
        subject_hits=scores, image_count=len(images), by_target=by_target,
        identical_before_first_update=identical, first_reference=dict(
            eligible=list(candidates), selected=best, effective=262,
        ),
    )


TIMING_MODES = ("serial", "batch", "rope", "packed", *MODES)


def summarize_costs(runs):
    """Use the same two-pass protocol for local runs and published measurements."""
    reference = runs["0-batch"]["hashes"]
    expected = {f"{step}-{session}" for step in range(33) for session in (1, 2)}
    regular, times, comparisons = {}, {}, {}
    for mode in TIMING_MODES:
        durations, totals, matches, clip_ms = [], [], [], []
        for trial in (0, 1):
            record = runs[f"{trial}-{mode}"]
            check(record["name"] == mode, f"{mode} label")
            check(record["hashes"].keys() == expected, f"{mode} hashes")
            log = record["log"]
            check({r["step"] for r in log} == set(range(33)), f"{mode} steps")
            for step in range(33):
                group = [r for r in log if r["step"] == step]
                # Serial uses two calls. A batch produces both blocks in one call.
                rows = sorted(r["rows"] for r in group)
                check(rows == ([[1], [2]] if mode == "serial" else [[1, 2]]), (mode, step))
                if step >= 5 and step not in (9, 22):
                    durations.append(sum(r["wall_ms"] for r in group))
            matches.append(sum(record["hashes"][k] == v for k, v in reference.items()))
            totals.append(round(sum(r["wall_ms"] for r in log) / 1000, 4))
            clip_ms.extend(ms for row in log for ms in row["clip_ms"])
        regular[mode] = round(median(durations), 3)
        times[mode] = mean(totals)
        comparisons[mode] = dict(
            regular_pooled_ms=regular[mode], regular_count=len(durations),
            runs_seconds=totals, matches=matches, n_clips=len(clip_ms),
            check_ms=round(median(clip_ms), 3) if clip_ms else None,
        )
    return dict(
        regular_ms=regular,
        regular_saving_percent=round(100 * (1 - regular["plain"] / regular["batch"]), 1),
        full_run_extra_percent=round(100 * (times["both"] / times["plain"] - 1), 1),
        trials=comparisons,
    )


def verify_costs(measurements):
    result = summarize_costs(json.loads((DATA / "timing.json").read_text()))
    for mode, trial in result["trials"].items():
        for metric, value in trial.items():
            check(measurements[mode][metric] == value, f"{mode} {metric}")
    return result


def read_local_costs(folder):
    runs = {}
    for mode in TIMING_MODES:
        for trial in (0, 1):
            key = f"{trial}-{mode}"
            runs[key] = json.loads((folder / f"{key}.json").read_text())
    return summarize_costs(runs)


def verify():
    summary = json.loads((DATA / "summary.json").read_text(encoding="utf-8"))
    return {
        **verify_playback(summary),
        **verify_switches(summary["matched"]),
        **verify_costs(summary["costs"]["measurements"]),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timing-dir", type=Path, help="Analyze local latency.py output instead")
    options = parser.parse_args()
    report = read_local_costs(options.timing_dir) if options.timing_dir else verify()
    print(json.dumps(report, indent=2, ensure_ascii=False))
