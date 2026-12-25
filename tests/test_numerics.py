"""Numerical and recorded-data checks. Neither model weights nor a graphics device are needed."""
import base64
import hashlib
import json
import math
import statistics
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from experiments import numerics as lab


ROOT = Path(__file__).resolve().parents[1]


def test_timestep_labels_and_indices_are_different():
    assert lab.nearest(750) == pytest.approx(0.75)
    assert lab.shift(0.75) == pytest.approx(0.9375)
    assert lab.nearest(938) == pytest.approx(0.93812375, abs=1e-6)
    assert lab.nearest(500) == pytest.approx(0.5006, abs=1e-6)
    for s in (0, 0.25, 0.75, 1):
        clean, noise, delta = 2, -1, 0.4
        mixed = (1 - s) * clean + s * noise
        result = lab.predict_clean(mixed, s, noise - clean + delta)
        assert result - clean == pytest.approx(-s * delta)


def test_four_pass_schedule_and_fish_frame_scores(capsys):
    records = json.loads((ROOT / "results/numerics.json").read_text(encoding="utf-8"))
    scene = records["guide"]["scenes"].index("小丑鱼")
    fish, = (c for c in records["clips"] if c["scene"] == scene and c["seed"] == 42)
    base = [1000, 750, 500, 250]
    for path, factor in (("stock", 1), ("half2", 2), ("half3", 3), ("mapped", 5)):
        steps = [round(1000 * lab.shift(i / 1000, factor)) for i in base]
        assert steps == fish[path]["labels"] == records["schedule"][path]["labels"]
    for method, frame_score, mean_score in (("stock", 68.59, 66.01), ("mapped", 73.33, 71.05)):
        scores = records["trace"]["fishScores"][method]
        assert len(scores) == 6
        assert round(scores[2], 2) == frame_score
        assert statistics.mean(scores) == pytest.approx(fish[method]["photo"], abs=0.0001)
        assert round(statistics.mean(scores), 2) == mean_score
    lab.records(records)
    output = capsys.readouterr().out
    assert "第 74 帧 68.59，六帧平均 66.01" in output
    assert "第 74 帧 73.33，六帧平均 71.05" in output


def test_unused_outputs_can_be_skipped_but_opening_values_are_still_read():
    # Last-layer output for 191 must be independent of 183..185, not of 0..2.
    history = [(i / 10, -i / 10) for i in range(9)]
    anchors = [[((1, 0), 1)] * 3 for _ in range(3)]
    all_rows = lab.recache(history, anchors, 9)
    other = [(10, 10)] * 3 + history[3:]
    assert len(all_rows) == 6
    assert lab.recache(other, anchors, 9) == pytest.approx(all_rows)
    assert lab.recache(history, anchors, 6) == pytest.approx(all_rows)
    assert lab.recache(history, anchors, 6, remove_anchors=True)[-1] != pytest.approx(all_rows[-1])


def test_history_rows_and_columns_have_different_roles():
    # Nine equal logits make attention the arithmetic mean.
    q = (0.0, 0.0)
    keys = [(1.0, 0.0)] * 9
    values = [1] * 3 + [0] * 6
    assert lab.attention(q, keys, values) == pytest.approx(1 / 3)
    assert lab.attention(q, keys[3:], values[3:]) == 0
    # A common time offset preserves a dot product if applied to both sides.
    q, k = (0.2, -0.4), (0.9, 0.1)
    before = lab.dot(lab.rotate(q, 184), lab.rotate(k, 188))
    after = lab.dot(lab.rotate(q, 1), lab.rotate(k, 5))
    assert before == pytest.approx(after)
    # For very large logits, exponentials must stay finite, even between tiles.
    q, keys = (100.0,), [(-100.0,), (0.1,), (80.0,), (81.0,)]
    values = [2, 8, 3, 4]
    expected = lab.attention(q, keys, values)
    for width in (1, 2, 3, 4, 5):
        result = lab.tiled_attention(q, keys, values, width)
        assert math.isfinite(result)
        assert result == pytest.approx(expected)
    lab.cache_demo(trials=4)


def test_memory_counts_only_two_caches():
    video, text = lab.kv_bytes(384, 224, 1, 9)
    assert video / 2**20 == 531.5625
    assert text / 2**20 == 90
    larger, same = lab.kv_bytes(768, 448, 1, 9)
    assert (larger, same) == (4 * video, text)
    assert lab.kv_bytes(384, 224, 6, 12) == (8 * video, 6 * text)
    with pytest.raises(ValueError):
        lab.kv_bytes(384, 225, 1, 9)


def test_dmd_fixed_target_and_historical_counts(capsys):
    lab.dmd_demo()
    assert "0.475" in capsys.readouterr().out
    results = json.loads((ROOT / "results/numerics.json").read_text(encoding="utf-8"))
    lab.records(results)
    assert results["trace"]["first"] == 9 + 63 * 12 + 1
    refs = {r["run"]: r for r in json.loads((ROOT / "results/capacity.json").read_text())}
    for key, stats in results["cohorts"].items():
        if "slowest_fps" in stats:
            assert stats["slowest_fps"] == pytest.approx(refs[key]["slowest_fps"])
    scratch = results["scratch"]
    assert scratch["first"]["temp_mib"] - scratch["lean"]["temp_mib"] == (
        lab.kv_bytes(384, 224, 6, 6)[0] * 29 / 30 / 2**20
    )
    assert scratch["images_checked"] == 6 * (88 * 12 - 3)


def test_architecture_matches_the_recorded_room():
    diagram = (ROOT / "docs/figures/architecture.svg").read_text(encoding="utf-8")
    data = json.loads((ROOT / "results/numerics.json").read_text(encoding="utf-8"))
    images = ET.fromstring(diagram).findall(".//{*}image")
    hashes = [p["sha256"] for p in data["photos"] if p["room"] == "B"]
    assert len(images) == len(hashes) == 4
    for image, expected in zip(images, hashes, strict=True):
        uri = image.attrib["{http://www.w3.org/1999/xlink}href"]
        payload = uri.removeprefix("data:image/jpeg;base64,")
        assert hashlib.sha256(base64.b64decode(payload, validate=True)).hexdigest() == expected

    trace = data["trace"]
    for step in (0, 1):
        position = trace["position"] + 3 * step
        first = trace["first"] + 12 * step
        assert f"{position}–{position + 2} → 第 {first}–{first + 11} 帧" in diagram


def test_correction_distinguishes_changed_method_from_later_observation():
    data = json.loads((ROOT / "results/numerics.json").read_text(encoding="utf-8"))
    events = data["events"]
    rooms = {event["room"] for event in events}
    assert len(rooms) == 5
    for room in rooms:
        goals = [e["goal"] for e in events if e["room"] == room]
        assert len(set(goals)) == 2 and goals == goals[:2] * 8

    flags = dict(zip(data["guide"]["flagOrder"], data["flags"], strict=True))

    def hits(method, phase):
        return {i for i, values in enumerate(flags[method]) if values[phase]}

    ordinary_late = hits("fbase18", 2)
    focused_early = hits("ffocus18", 1)
    focused_late = hits("ffocus18", 2)
    assert (len(ordinary_late), len(focused_early), len(focused_late)) == (68, 56, 76)
    method_gains = focused_late - ordinary_late
    time_gains = focused_late - focused_early
    assert len(method_gains) == 9 and len(ordinary_late - focused_late) == 1
    assert len(time_gains) == 20 and not focused_early - focused_late
    assert len(method_gains & time_gains) == 8
