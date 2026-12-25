"""Cross-check the historical measurements, without a GPU."""
import json
from pathlib import Path
import statistics

import pytest


ROOT = Path(__file__).resolve().parents[1]


def records(name):
    return json.loads((ROOT / "results" / f"{name}.json").read_text(encoding="utf-8"))


def test_batch_rounds_are_distinct_from_admission_limits():
    fixed = {r["run"]: r for r in records("capacity")}
    runs = records("numerics")["cohorts"]
    for name in ("fbase18", "pair8direct", "sm40direct8"):
        row = runs[name]
        assert row["slowest_fps"] == fixed[name]["slowest_fps"]
        assert fixed[name]["target_fps"] == 20 and fixed[name]["seconds"] == 180
        assert (row["rounds"]["0"]["full"] > 600) == (name == "pair8direct")
    live = next(r for r in records("capacity-lifecycle") if r["key"] == "stream16b")
    stages = {s["name"]: s for s in live["stages"]}
    assert stages["budget_cut"]["available"] == 0
    assert stages["budget_cut"]["used"] == 2


def test_per_prompt_latency_and_frame_boundaries():
    evidence = records("latency-breakdown")
    samples = evidence["measurements"]
    assert len(samples) == 80
    for index, target in enumerate(evidence["mean_ms"]):
        assert statistics.mean(row[3 + index] for row in samples) == pytest.approx(target, abs=0.001)
    assert sorted(samples, key=lambda r: r[-1])[75][:3] == ["B", 14, 2386]
    assert {r[0]: r[2] for r in samples if r[1] == 14} == {
        "A": 2386, "B": 2386, "C": 2374, "D": 2374, "E": 2374,
    }
