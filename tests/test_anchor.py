"""The live review uses a GPU, but the selection criteria do not need one."""

import gc
from types import SimpleNamespace
import weakref

import numpy as np
import pytest

from longlive.consistency import anchor
from experiments.anchor_study import retry_cuts


class Buffer(np.ndarray):
    def clone(self):
        return self.copy()


class Source:
    def __init__(self):
        self.state = dict(
            current_start_frame=21,
            _text_conditioning_last_encoded_prompts=[dict(text="new", weight=1.0)],
            recache_buffer=np.zeros((1, 9, 3)).view(Buffer),
        )


def make():
    engine = SimpleNamespace(slots={2: Source()})

    def compare(image, captions):
        assert captions == ("old", "new")
        return image

    return anchor.AnchorPicker(engine, 2, SimpleNamespace(scores=compare), "old", "new")


def see(pick, old, new):
    state = pick.engine.slots[2].state
    state["current_start_frame"] += 3
    state["recache_buffer"][:, -3:] = state["current_start_frame"]
    pick.inspect((old, new), 4 * state["current_start_frame"] - 3)


def test_selects_highest_eligible_target_score_after_five_blocks(monkeypatch):
    pick = make()
    applied = []
    monkeypatch.setattr(anchor, "replace_opening", lambda *args: applied.append(args))
    # Frame 93 has the largest gap. Frame 105 has the highest eligible score.
    # Frame 117 wins by too little. Frame 129 ties 105, favor the earlier one.
    for old, new in [(0.11, 0.31), (0.28, 0.34), (0.35, 0.351), (0.3, 0.34)]:
        see(pick, old, new)
        assert not applied and not pick.status()["changed"]
    see(pick, 0.39, 0.32)
    assert pick.status() == dict(
        count=5,
        limit=5,
        matched=3,
        guess="原描述",
        best=105,
        changed=True,
        done=True,
        applied=142,
    )
    assert len(applied) == 1 and applied[0][:3] == (pick.engine, 2, pick.source())
    latent = applied[0][-1]
    assert latent.shape == (1, 3, 3)
    assert np.all(latent == 27) and not pick.wanted and pick.latent is None
    with pytest.raises(RuntimeError, match="stale"):
        see(pick, 0.2, 0.4)


@pytest.mark.parametrize("wins", [0, 1])
def test_weak_evidence_preserves_the_current_opening_and_discards_candidate(wins):
    pick = make()
    for step in range(5):
        see(pick, 0.25, 0.35 if step < wins else 0.255)
    assert pick.status()["done"] and not pick.status()["changed"]
    assert pick.applied is None and pick.latent is None
    assert pick.matched == wins


def test_retired_room_is_rejected_and_cannot_be_kept_alive():
    pick = make()
    see(pick, 0.2, 0.4)
    old = weakref.ref(pick.engine.slots[2])
    pick.engine.slots[2] = Source()
    gc.collect()
    assert old() is None
    with pytest.raises(RuntimeError, match="stale"):
        see(pick, 0.2, 0.4)


def test_invalid_candidates_cannot_alter_any_opening():
    pick = make()
    with pytest.raises(RuntimeError, match="stale"):
        pick.inspect((0.2, 0.4), 93)
    with pytest.raises(ValueError, match="scores"):
        see(pick, float("nan"), 0.4)
    src = pick.engine.slots[2]
    src.state["_text_conditioning_last_encoded_prompts"] = [
        dict(text="later", weight=1.0)
    ]
    with pytest.raises(RuntimeError, match="stale"):
        pick.inspect((0.2, 0.4), 93)
    assert not pick.count and not pick.matched


def test_hide_the_old_scene_only_on_the_two_diagnostic_rows_until_replaced():
    assert retry_cuts(-1, set()) == (0, 0, 0, 0, 0)
    assert retry_cuts(0, set()) == retry_cuts(4, set()) == (0, 0, 0, 3, 0)
    assert retry_cuts(5, {3}) == (0, 0, 0, 0, 3)
    assert retry_cuts(5, {4}) == (0, 0, 0, 3, 0)
    assert retry_cuts(10, {3, 4}) == (0, 0, 0, 0, 0)
