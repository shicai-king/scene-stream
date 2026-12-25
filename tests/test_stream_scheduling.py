import itertools
import math
import pytest
from longlive.inference.scheduling import Placement, Ready, choose


def room(key, deadline, position=12, geometry=(384, 224)):
    return Ready(key, geometry, position, deadline)


def cost(batch):
    return {1: 0.150, 2: 0.230, 3: 0.310}[len(batch)]


def test_lesson_deadlines_and_overload():
    lead = room(1, 0.200)
    boat = room(2, 0.500)
    assert choose([boat, lead], 0, cost, maximum=2).sessions == (1,)
    assert choose([boat, room(1, 0.300)], 0, cost, maximum=2).sessions == (1, 2)
    assert choose([boat, room(1, 0.300)], 0, cost, maximum=2, reserve=0.080).sessions == (1,)
    late = choose([boat, lead], 0.200, cost, maximum=2)
    assert late.overloaded and late.sessions == (1, 2)
    assert late.slack == pytest.approx(-0.230)


def test_incompatible_waiter_and_first_block():
    fresh = room(3, 0.35, 0)
    regular = [room(2, 0.7, 27), room(1, 0.3, 12)]
    assert choose([fresh, *regular], 0, cost, maximum=3).sessions == (1,)
    assert choose([fresh, *regular], 0.25, cost, maximum=3).sessions[0] == 1
    assert choose([fresh, room(2, 0.7, 27)], 0.26, cost, maximum=3).sessions == (3,)
    for other in (room(2, 0.7, 3), room(2, 0.7, 6), room(2, 0.7, 9), room(2, 0.7, 27, (352, 192))):
        assert choose([other, regular[1]], 0, cost, maximum=3).sessions == (1,)
    assert choose(regular, 0, cost, maximum=3).sessions == (1, 2)
    assert choose(regular, 0, cost, maximum=1).sessions == (1,)


def test_reject_bad_scheduler_inputs():
    assert choose([], 0, cost, maximum=1) is None
    for rooms in [[room(1, 0.5)] * 2, [room(1, 0.5)]]:
        with pytest.raises(ValueError):
            choose(rooms, 0, lambda _: math.nan, maximum=1)
    for n in [-3, 7]:
        with pytest.raises(ValueError):
            room(1, 0.5, n)


def test_placement_swaps_preserve_unselected_rows_and_new_lifetime():
    table = Placement(6)
    memory = [None] * 6
    for i in range(6):
        memory[table.bind(i)] = i
    for size in (6, 4, 3, 2, 1, 5):
        for items in itertools.permutations(range(6), size):
            original = list(table.rows)
            picked, swaps = table.pack(items)
            for a, b in swaps:
                memory[a], memory[b] = memory[b], memory[a]
            assert set(picked) == set(items)
            assert table.rows == memory
            assert len(swaps) == len(set(items) - set(original[:size]))
    memory[table.rows.index(4)] = None
    table.release(4)
    picked, swaps = table.pack([1, 2, 3, 5, 0])
    for a, b in swaps:
        memory[a], memory[b] = memory[b], memory[a]
    new = table.bind(19)
    assert memory[new] is None
    assert set(picked) == {1, 2, 3, 5, 0}
    for values in ([4], [2, 2], []):
        with pytest.raises(ValueError):
            table.pack(values)
    with pytest.raises(ValueError):
        table.bind(19)


def test_accounts_for_all_pending_work_before_opening_a_new_batch_shape():
    six = [room(i, 0.603) for i in range(6)]

    def predicted(items):
        # Five has the best immediate throughput, but starting six at
        # once can meet every deadline without the extra singleton call.
        return [0.0, 0.145, 0.22, 0.29, 0.36, 0.425, 0.540][len(items)]

    previous = choose(six, 0, predicted, maximum=6, reserve=0.01)
    assert len(previous.sessions) == 5
    revised = choose(six, 0, predicted, maximum=6, reserve=0.01, lookahead=True)
    assert len(revised.sessions) == 6
    # The original two-room lesson must still hold.
    assert choose([room(1, 0.2), room(2, 0.5)], 0, cost, maximum=2, lookahead=True).sessions == (1,)
    assert choose([room(1, 0.3), room(2, 0.5)], 0, cost, maximum=2, lookahead=True).sessions == (
        1,
        2,
    )


def test_keep_full_cohort_when_splitting_has_no_stall_benefit():
    def pred(items):
        return [0.0, 0.117, 0.215, 0.285, 0.355, 0.527, 0.601][len(items)]

    six = [room(i, 1) for i in range(6)]
    assert len(choose(six, 0, pred, maximum=6, lookahead=True).sessions) < 6
    stable = dict(maximum=6, lookahead=True, split_threshold=0.05)
    assert len(choose(six, 0, pred, **stable).sessions) == 6
    assert choose([room(1, 0.2), room(2, 0.5)], 0, cost, **stable).sessions == (1,)
    assert choose([room(1, 0.3), room(2, 0.5)], 0, cost, **stable).sessions == (1, 2)
    with pytest.raises(ValueError):
        choose(six, 0, pred, maximum=6, split_threshold=0.05)
