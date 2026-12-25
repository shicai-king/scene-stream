"""Reproducibility checks that require no model download or GPU."""

from hashlib import sha256
import json
from pathlib import Path
import re

import pytest

from experiments import verify
from experiments.switch_ablation import CUES, MODES
from longlive.consistency import assets
from longlive.consistency.control import Stream
from longlive.consistency.policy import candidates, EXAMPLES
from longlive.prompts import PROMPTS, SCENES
from longlive.serving import local, shared
from longlive.serving.device import model_environment


def test_fixed_replay_matches_the_published_cues_and_labels():
    assert MODES == verify.MODES
    assert len(set(EXAMPLES.values())) == len(EXAMPLES) == 9
    assert SCENES[CUES[0]][0] == "小丑鱼"
    for (step, scene), (target, start) in zip(list(CUES.items())[1:], verify.CUES, strict=True):
        names, texts, index = candidates(PROMPTS[CUES[0]], PROMPTS[scene])
        assert names[index] == target and len(texts) == 9
        stream = Stream(1, 42)
        stream.pos = step * 3
        assert stream.frames + 1 == start
    assert all(r.initial_prompt in EXAMPLES for r in shared.demo_settings().rooms)


def test_paired_results_and_image_evidence():
    actual = verify.verify()
    assert actual["image_count"] == 2656
    assert actual["browser_frames"] == 8437
    assert actual["subject_hits"] == {
        "plain": [19, 31], "residual": [25, 30], "opening": [28, 32], "both": [32, 32],
    }
    assert actual["first_reference"] == dict(
        eligible=[237, 249, 261], selected=249, effective=262,
    )
    assert actual["identical_before_first_update"] == {
        "plain/opening": 40, "residual/both": 40,
    }
    assert actual["regular_saving_percent"] == 12.1
    assert actual["full_run_extra_percent"] == 15.0


def test_returns_count_transitions_not_individual_frames():
    records = verify.table("images.csv")
    counts, _ = verify.paired_switches(records, range(42, 50))
    assert [counts[k]["向日葵"]["fish_return"] for k in MODES] == [8, 8, 0, 0]
    assert [counts[k]["电车"]["fish_return"] for k in MODES] == [2, 0, 1, 0]
    assert all(v["reached"] == 8 for mode in counts.values() for v in mode.values())
    # Seeing fish before the sunflower appears cannot count as a return.
    for row in records:
        if row[:3] == ["42", "plain", "向日葵"]:
            row[5:7] = ["小丑鱼", "0"]
    counts, _ = verify.paired_switches(records, range(42, 50))
    assert counts["plain"]["向日葵"]["reached"] == 7
    assert counts["plain"]["向日葵"]["fish_return"] == 7


@pytest.mark.parametrize("defect", ["missing", "duplicate", "time", "digest"])
def test_image_grid_rejects_corruption(defect):
    records = verify.table("images.csv")
    if defect == "missing":
        records.pop()
    elif defect == "duplicate":
        records[-1] = records[0]
    elif defect == "time":
        records[10][4] = "0.2"
    elif defect == "digest":
        records[0][-1] = "0" * 64
    with pytest.raises(ValueError, match="Measurement mismatch"):
        verify.paired_switches(records, range(42, 50))


def test_local_latency_measurements_use_the_same_analysis(tmp_path):
    records = json.loads((verify.DATA / "timing.json").read_text())
    for label, log in records.items():
        (tmp_path / f"{label}.json").write_text(json.dumps(log))
    local = verify.read_local_costs(tmp_path)
    assert local["trials"]["both"]["n_clips"] == 50
    assert local["trials"]["plain"]["matches"] == [66, 66]
    assert local["trials"]["serial"]["matches"] == [0, 0]
    records["0-plain"]["log"][0]["rows"] = [1, 1]
    with pytest.raises(ValueError, match="Measurement mismatch"):
        verify.summarize_costs(records)


def test_pinned_observer_files_and_content_validation(monkeypatch, tmp_path):
    assert assets.DEFAULT_CLIP == Path("models/clip-vit-base-patch32")
    assert re.fullmatch("[0-9a-f]{40}", assets.CLIP["revision"])
    manifest = assets.CLIP["files"]
    assert len({f["path"] for f in manifest}) == len(manifest) == 7
    assert all(f["size"] > 0 and re.fullmatch("[0-9a-f]{64}", f["sha256"]) for f in manifest)
    fake = [{"path": "weights", "size": 3, "sha256": sha256(b"abc").hexdigest()}]
    monkeypatch.setitem(assets.CLIP, "files", fake)
    file = tmp_path / "weights"
    file.write_bytes(b"abc")
    assets.verify_clip(tmp_path)
    file.write_bytes(b"xyz")
    with pytest.raises(ValueError, match="checksum mismatch"):
        assets.verify_clip(tmp_path)
    file.unlink()
    with pytest.raises(ValueError, match="pinned CLIP files"):
        assets.verify_clip(tmp_path)


def test_launch_has_private_state_and_explicit_model_directory(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    clip = Path("observer")
    web = Path("dist/index.html")
    for directory in ("vendor/scope/src", "models", "runtime/scope-env/bin", "dist"):
        Path(directory).mkdir(parents=True)
    Path("runtime/scope-env/bin/python").touch()
    web.touch()
    seen = []
    monkeypatch.setattr(local, "verify_clip", seen.append)
    monkeypatch.setattr(local.os, "umask", lambda _: None)
    with pytest.raises(SystemExit):
        local.prepare_run([1, 1], clip, web=web)
    folder = local.prepare_run([2], clip, web=web)
    assert seen == [clip]
    assert folder.parent == tmp_path / "cache" and folder.stat().st_mode & 0o077 == 0
    assert capsys.readouterr().out.strip() == f"SOCKET={folder}/stream.sock"
    env = model_environment("example-device", 7, folder, clip)
    assert env["PAIR_CLIP"] == str(clip.resolve())
    assert env["CUDA_VISIBLE_DEVICES"] == "example-device"
    assert env["HF_HUB_OFFLINE"] == "1"
    assert env["PYTHONPATH"].split(":")[0] == str(verify.ROOT)
    assert "demo" not in env["PYTHONPATH"].split(":")
