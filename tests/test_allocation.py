import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.allocation import Participant, allocate_day  # noqa: E402


def test_empty_and_zero_generation():
    assert allocate_day(0, []) == {}
    assert allocate_day(0, [Participant(1, 1, 100)]) == {1: 0}
    assert allocate_day(100, []) == {}


def test_simple_proportional_split():
    # shares 1:2 -> 4 and 8 out of a generation of 12, both within consumption
    result = allocate_day(12, [Participant(1, 1, 100), Participant(2, 2, 100)])
    assert result == {1: 4, 2: 8}


def test_cap_redistributes_to_unsaturated():
    # generation 10, shares 1:1, consumption 2 and 100 -> 2 and 8
    result = allocate_day(10, [Participant(1, 1, 2), Participant(2, 1, 100)])
    assert result == {1: 2, 2: 8}


def test_cascade_caps_several_rounds():
    result = allocate_day(
        30,
        [Participant(1, 1, 1), Participant(2, 1, 2), Participant(3, 1, 100)],
    )
    assert result == {1: 1, 2: 2, 3: 27}


def test_generation_exceeds_total_consumption():
    result = allocate_day(50, [Participant(1, 1, 3), Participant(2, 2, 4)])
    assert result == {1: 3, 2: 4}


def test_floor_then_largest_remainder():
    # shares 1:1:1, generation 10 -> 10/3 = 3 remainder 1/3 each.  Floors give
    # 9; the single spare unit goes to an exact tie broken by lowest id.
    result = allocate_day(10, [Participant(3, 1, 100), Participant(1, 1, 100),
                               Participant(2, 1, 100)])
    assert result == {1: 4, 2: 3, 3: 3}


def test_remainder_ordering_prefers_bigger_fraction():
    # shares 1:1:2, generation 3 -> 0.75, 0.75, 1.5.  Floors give 0,0,1 and
    # two residual units; the two largest remainders (0.75 for households 1
    # and 2) take them, ahead of household 3's 0.5.
    result = allocate_day(3, [Participant(3, 2, 100), Participant(1, 1, 100),
                              Participant(2, 1, 100)])
    assert result == {1: 1, 2: 1, 3: 1}


def test_residual_never_gives_two_units_to_one_household():
    # shares 5:1:1, generation 3 -> 15/7, 3/7, 3/7.  Floors 2,0,0 = 2.  One
    # residual unit goes to the largest remainder (3/7, tie between 2 and 3,
    # broken by id), so household 1 cannot top up even though it is the
    # largest shareholder and is still far below its consumption.
    result = allocate_day(3, [Participant(1, 5, 100), Participant(2, 1, 100),
                              Participant(3, 1, 100)])
    assert result == {1: 2, 2: 1, 3: 0}


def test_residual_one_extra_unit_only_per_household():
    # shares 1:1:1, generation 8 -> 8/3 each.  Floors 2,2,2 = 6, residual 2:
    # households 1 and 2 each take exactly one, household 1 not two.
    result = allocate_day(8, [Participant(1, 1, 100), Participant(2, 1, 100),
                              Participant(3, 1, 100)])
    assert result == {1: 3, 2: 3, 3: 2}


def test_zero_consumption_households_get_nothing():
    result = allocate_day(10, [Participant(1, 5, 0), Participant(2, 1, 10)])
    assert result == {1: 0, 2: 10}


def test_one_extra_unit_per_household_only():
    # 1 unit of generation among 3 equal households: only one may get it.
    result = allocate_day(1, [Participant(i, 1, 10) for i in (1, 2, 3)])
    assert sum(result.values()) == 1
    assert result[1] == 1


def test_never_exceeds_consumption():
    result = allocate_day(1000, [Participant(1, 1, 2), Participant(2, 2, 3)])
    assert result == {1: 2, 2: 3}


def test_share_zero_rejected():
    with pytest.raises(ValueError):
        allocate_day(5, [Participant(1, 0, 10)])


def test_negative_consumption_rejected():
    with pytest.raises(ValueError):
        allocate_day(5, [Participant(1, 1, -1)])


def test_duplicate_household_rejected():
    with pytest.raises(ValueError):
        allocate_day(5, [Participant(1, 1, 10), Participant(1, 2, 10)])


def test_negative_generation_rejected():
    with pytest.raises(ValueError):
        allocate_day(-1, [])


def test_three_households_fractions_order():
    # shares 3:2:1, generation 10 -> 5, 10/3, 5/3.  Floors 5,3,1 = 9, residual
    # 1 goes to household 2 (fraction 1/3) over household 3 (fraction 2/3)?
    # No: 2/3 > 1/3 so household 3 gets it.
    result = allocate_day(10, [Participant(1, 3, 100), Participant(2, 2, 100),
                               Participant(3, 1, 100)])
    assert result == {1: 5, 2: 3, 3: 2}


def test_no_float_drift_large_numbers():
    people = [Participant(i, 7, 10**9) for i in range(1, 40)]
    result = allocate_day(10**9, people)
    assert sum(result.values()) == 10**9
    assert len({v for v in result.values()}) <= 2


def test_saturated_surplus_exactly_consumed():
    # Generation exactly equals total consumption: everyone gets exactly what
    # they used, regardless of shares.
    result = allocate_day(7, [Participant(1, 100, 5), Participant(2, 1, 2)])
    assert result == {1: 5, 2: 2}
