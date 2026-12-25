import json

import pytest
from pydantic import ValidationError

from longlive.rooms.calibration import Card, Run, evaluate, ranked
from scripts import room_capacity


def record(**updates):
    values = dict(run="example", card="lab card", total_mib=81920, budget_mib=16384,
                  engine="lab", width=384, height=224, rooms=2, viewers_per_room=2,
                  target_fps=20, seconds=180, peak_mib=14990, slowest_fps=19.95,
                  longest_gap_ms=230, changes=40, changes_seen=40, change_p95_ms=1900)
    return Run(**(values | updates))


def test_budgets_are_not_hardware_results():
    big = Card(name="lab card", total_mib=81920, free_mib=81000)
    little = Card(name="another card", total_mib=16384, free_mib=16200)
    assert evaluate(record(), big).verdict == "observed"
    assert evaluate(record(), little).verdict == "retest_card"
    assert evaluate(record(), big, budget_mib=16200).verdict == "retest_budget"
    less_free = big.model_copy(update={"free_mib": 16200})
    assert evaluate(record(), less_free, budget_mib=50000).verdict == "retest_budget"
    assert evaluate(record(), less_free).verdict == "retest_budget"
    assert evaluate(record(), big, budget_mib=16000).verdict == "tight"
    assert evaluate(record(), little, budget_mib=0).verdict == "tight"
    assert evaluate(record(), big.model_copy(update={"free_mib": 9000}), budget_mib=16384).verdict == "tight"


@pytest.mark.parametrize(("change", "verdict"), [
    ({"seconds": 179}, "short"), ({"slowest_fps": 19.49}, "slow"),
    ({"changes_seen": 39}, "slow"), ({"longest_gap_ms": 501}, "slow"),
    ({"change_p95_ms": 2501}, "slow"),
])
def test_only_complete_reliable_matches(change, verdict):
    card = Card(name="lab card", total_mib=81920, free_mib=81000)
    assert evaluate(record(**change), card).verdict == verdict


def test_do_not_extrapolate_across_room_counts():
    card = Card(name="lab card", total_mib=81920, free_mib=81000)
    options = [evaluate(record(rooms=8, seconds=60), card), evaluate(record(), card)]
    assert ranked(options)[0].run.rooms == 2
    assert ranked(options, requested_rooms=3) == []
    with pytest.raises(ValidationError):
        record(peak_mib=16385)
    with pytest.raises(ValidationError):
        record(slowest_fps=float("nan"))


def test_capacity_cli_with_simulated_and_queried_cards(tmp_path, capsys, monkeypatch):
    path = tmp_path / "test.json"
    path.write_text(json.dumps([record().model_dump()]))
    args = ["--data", str(path), "--json"]
    room_capacity.main(["--gib", "16", *args])
    assert json.loads(capsys.readouterr().out)["options"][0]["verdict"] == "retest_card"

    def query(argv, **kw):
        assert argv[:2] == ["nvidia-smi", "--id=4"]
        assert kw["timeout"] > 0
        return "lab card, 81920, 81000\n"

    monkeypatch.setattr(room_capacity.subprocess, "check_output", query)
    room_capacity.main(["--gpu", "4", *args])
    assert json.loads(capsys.readouterr().out)["options"][0]["verdict"] == "observed"
    room_capacity.main(["--gpu", "4", "--engine", "separate-process", *args])
    assert not json.loads(capsys.readouterr().out)["options"]


@pytest.mark.parametrize("data", [{}, [record().model_dump()] * 2])
def test_reject_malformed_registry(data, tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(data))
    with pytest.raises(SystemExit) as exc:
        room_capacity.main(["--gib", "16", "--data", str(path)])
    assert exc.value.code == 2


@pytest.mark.parametrize("argument", ["--budget-mib", "--reserve-mib"])
def test_empty_selection_does_not_allow_negative_memory(argument):
    with pytest.raises(SystemExit) as exc:
        room_capacity.main(["--gib", "16", "--rooms", "1000", argument, "-1"])
    assert exc.value.code == 2


def test_supplied_profiles_are_card_specific_and_have_distinct_limits():
    path = room_capacity.ROOT / "results" / "capacity.json"
    data = {r.run: r for r in map(Run.model_validate, json.loads(path.read_text()))}
    small = Card(name="untested", total_mib=16384, free_mib=16384)
    for name in ["detail640", "economy2hd", "economy3", "economy4plus"]:
        assert data[name].seconds == 180
        assert evaluate(data[name], small).verdict == "retest_card"
    assert evaluate(data["sm40direct8"], small).verdict == "tight"
    same = Card(name=data["sm40direct8"].card, total_mib=81920, free_mib=81920)
    assert evaluate(data["sm40direct8"], same, budget_mib=40960).verdict == "observed"
    assert evaluate(data["pair8direct"], same, budget_mib=40960).verdict == "slow"
