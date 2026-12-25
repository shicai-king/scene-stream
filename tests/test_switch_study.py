import pytest

from experiments.anchor_study import cuts
from experiments.switch_study import frame_start, picked, requests
from experiments.switch_review import outcome


def test_three_matched_settings_and_two_possible_scenes():
    for start in ((4,), (1,), (4, 1)):
        for i in range(15):
            commands = requests(42, i, start)
            assert len(commands) == len(start) * 3
            assert {r.seed for r in commands} == {42}
            assert {r.position for r in commands} == {i * 3}
            prompts = [p for p in start for _ in range(3)]
            assert [r.prompt for r in commands] == (
                prompts if i < 7 else [8] * len(prompts)
            )
    assert frame_start(0) == 1 and frame_start(7) == 82 and frame_start(8) == 94


def test_screen_never_uses_future_frame():
    items = [dict(seq=i, seconds=2 + i / 10) for i in range(10)]
    assert picked(items, 2.45) == 4
    assert picked(items, 2.5) == 5


def test_review_asks_for_visible_target_no_residue_and_visible_coral_on_same_frame():
    # Every individual test passes twice, but never on the same frame.
    x = outcome(["1000", "1101", "0001"], "boat")
    assert x["turtle"] and x["clear"] and x["coral"]
    assert not x["all"]
    assert outcome(["1001", "1011", "0100"], "boat")["all"]
    assert not outcome(["1001", "1011", "0100"], "fish")["all"]


def test_unknown_is_not_an_absence_and_data_must_be_complete():
    assert not outcome(["1?01"] * 3, "boat")["clear"]
    assert not outcome(["1?01"] * 3, "boat")["remnant"]
    with pytest.raises(ValueError):
        outcome(["1001"], "boat")
    with pytest.raises(ValueError):
        outcome(["bad!"] * 3, "boat")


def test_opening_exclusion_only_applies_to_intended_rows_and_intervals():
    assert cuts(-1, False) == (0, 0, 0, 0)
    assert cuts(0, True) == (0, 3, 0, 3)
    assert cuts(0, False) == (0, 3, 0, 6)
    assert cuts(1, False) == (0, 3, 0, 3)
    assert cuts(2, False) == (0, 3, 3, 3)
