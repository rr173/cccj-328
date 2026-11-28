"""Daily quota allocation.

The algorithm is exact: all intermediate proportional values are represented
as :class:`fractions.Fraction`, never floats, so floors and remainders are
reproducible across platforms.

For one local calendar day:

1. Households that consumed electricity that day participate.  The day's
   integer generation is distributed among them in proportion to their
   positive integer shares, but no household may receive more than its own
   consumption.
2. Whenever a household would receive more than its consumption it is capped
   at its consumption, and the surplus is redistributed among the remaining
   unsaturated households, again in proportion to shares.  This repeats until
   either the generation is exhausted or every participating household is
   saturated.
3. Each continuous allocation is rounded down.  The remaining units -- the sum
   of the fractional parts, always an integer -- are handed out one at a time,
   at most one per household and never beyond its consumption, to households
   with the largest fractional remainders.  Equal remainders are broken by
   ascending household number.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable


@dataclass(frozen=True)
class Participant:
    household_id: int
    share: int
    consumption: int


def allocate_day(generation: int, participants: Iterable[Participant]) -> dict[int, int]:
    """Return ``{household_id: integer quota}`` for a single day.

    ``generation`` must be a non-negative integer.  Participants must have
    positive shares and non-negative integer consumption.  The sum of the
    returned quotas never exceeds ``generation`` nor total consumption.
    Households with zero consumption always receive zero.
    """
    if not isinstance(generation, int) or isinstance(generation, bool):
        raise TypeError("generation must be an int")
    if generation < 0:
        raise ValueError("generation must be non-negative")

    people = list(participants)
    seen: set[int] = set()
    for p in people:
        if not isinstance(p.household_id, int) or isinstance(p.household_id, bool):
            raise TypeError("household_id must be an int")
        if p.household_id in seen:
            raise ValueError(f"duplicate household {p.household_id}")
        seen.add(p.household_id)
        if not isinstance(p.share, int) or isinstance(p.share, bool) or p.share <= 0:
            raise ValueError(f"household {p.household_id} share must be a positive int")
        if (
            not isinstance(p.consumption, int)
            or isinstance(p.consumption, bool)
            or p.consumption < 0
        ):
            raise ValueError(
                f"household {p.household_id} consumption must be a non-negative int"
            )

    # ``continuous`` holds the exact fractional quota earned by each household
    # under the water-filling procedure.
    continuous: dict[int, Fraction] = {p.household_id: Fraction(0) for p in people}
    consumption = {p.household_id: p.consumption for p in people}
    active = {p.household_id: p for p in people if p.consumption > 0}
    remaining = Fraction(generation)

    while remaining > 0 and active:
        total_share = sum(p.share for p in active.values())
        newly_capped: dict[int, Fraction] = {}
        for hid, p in active.items():
            granted = remaining * Fraction(p.share, total_share)
            room = p.consumption - continuous[hid]
            if granted >= room:
                newly_capped[hid] = room
        if not newly_capped:
            for hid, p in active.items():
                continuous[hid] += remaining * Fraction(p.share, total_share)
            remaining = Fraction(0)
        else:
            # Cap every household that ran out of headroom this round and
            # redistribute what is left among the survivors.
            for hid, granted in newly_capped.items():
                continuous[hid] += granted
                remaining -= granted
                del active[hid]

    floors = {hid: int(value) for hid, value in continuous.items()}
    # The spare units are the sum of the fractional parts.  This is an integer
    # and differs from ``generation - sum(floors)`` when generation exceeds
    # total consumption (surplus cannot be placed anywhere).
    residual = int(sum(continuous[hid] - floors[hid] for hid in continuous))

    # ``residual`` equals the sum of fractional parts and is therefore an
    # integer.  Hand out at most one extra unit per household, largest
    # fractional remainder first, then lowest household number, never beyond
    # the household's consumption.
    order = sorted(
        continuous,
        key=lambda hid: (-(continuous[hid] - floors[hid]), hid),
    )
    for hid in order:
        if residual == 0:
            break
        if floors[hid] < consumption[hid]:
            floors[hid] += 1
            residual -= 1
    return floors
