"""Read the day's inputs and compute quotas.

A local calendar day is the unit of settlement.  For one day we load:

* every metering point and, if any, the single ownership interval containing
  that day -- the database forbids overlapping intervals per meter;
* the household's current share;
* the day's reading, if one exists.

The absence of a reading row is *missing*; a row with ``usage = 0`` is a
reading of zero.  Missing readings for owned meters make the day unsettleable.
"""

from __future__ import annotations

import calendar
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date

from .allocation import Participant, allocate_day


@dataclass
class DayHousehold:
    household_id: int
    share: int
    consumption: int
    kwh: int
    meters: list[dict] = field(default_factory=list)


@dataclass
class DayResult:
    day: str
    generation: int
    generation_present: bool
    households: list[DayHousehold]
    missing: list[dict]
    unowned_meters: list[dict]

    @property
    def allocations(self) -> dict[int, int]:
        return {h.household_id: h.kwh for h in self.households}

    @property
    def missing_generation(self) -> bool:
        return not self.generation_present

    @property
    def settleable(self) -> bool:
        # A missing reading is a hard gap.  So is a missing generation figure
        # on a day that has something to allocate: zero generation is a real,
        # recordable value and must not be assumed.
        return not self.missing and (self.generation_present or not self.households)


DAY_SQL = """
SELECT m.id                AS meter_id,
       m.label             AS label,
       o.id                AS ownership_id,
       o.household_id      AS household_id,
       o.start_date        AS start_date,
       o.end_date          AS end_date,
       h.share             AS share,
       r.usage             AS usage
FROM meters m
LEFT JOIN ownerships o
       ON o.meter_id = m.id
      AND o.start_date <= :day
      AND (o.end_date IS NULL OR :day < o.end_date)
LEFT JOIN households h ON h.id = o.household_id
LEFT JOIN readings r   ON r.meter_id = m.id AND r.day = :day
ORDER BY m.id
"""


def month_days(month: str) -> list[str]:
    year, number = int(month[:4]), int(month[5:])
    last = calendar.monthrange(year, number)[1]
    return [date(year, number, d).isoformat() for d in range(1, last + 1)]


def load_day(conn: sqlite3.Connection, day: str) -> DayResult:
    gen_row = conn.execute(
        "SELECT generation FROM generation WHERE day = ?", (day,)
    ).fetchone()
    generation = int(gen_row["generation"]) if gen_row is not None else 0
    generation_present = gen_row is not None

    by_household: dict[int, DayHousehold] = {}
    missing: list[dict] = []
    unowned: list[dict] = []

    for row in conn.execute(DAY_SQL, {"day": day}):
        household_id = row["household_id"]
        usage = row["usage"]
        meter_info = {
            "meter_id": row["meter_id"],
            "label": row["label"],
            "ownership_id": row["ownership_id"],
            "household_id": household_id,
            "ownership_start": row["start_date"],
            "ownership_end": row["end_date"],
            "usage": usage,
        }
        if household_id is None:
            unowned.append(meter_info)
            continue
        person = by_household.get(household_id)
        if person is None:
            person = DayHousehold(
                household_id=household_id,
                share=int(row["share"]),
                consumption=0,
                kwh=0,
            )
            by_household[household_id] = person
        person.meters.append(meter_info)
        if usage is None:
            missing.append(
                {
                    "meter_id": row["meter_id"],
                    "label": row["label"],
                    "household_id": household_id,
                }
            )
        else:
            person.consumption += int(usage)

    households = [by_household[hid] for hid in sorted(by_household)]

    if missing:
        # The day cannot be settled; still return the readings we have so the
        # gap report is useful, but do not allocate.
        return DayResult(
            day=day,
            generation=generation,
            generation_present=generation_present,
            households=households,
            missing=missing,
            unowned_meters=unowned,
        )

    people = [
        Participant(h.household_id, h.share, h.consumption)
        for h in households
        if h.consumption > 0
    ]
    quotas = allocate_day(generation, people)
    for h in households:
        h.kwh = quotas.get(h.household_id, 0)

    return DayResult(
        day=day,
        generation=generation,
        generation_present=generation_present,
        households=households,
        missing=missing,
        unowned_meters=unowned,
    )


def load_month(conn: sqlite3.Connection, month: str) -> list[DayResult]:
    return [load_day(conn, day) for day in month_days(month)]


def gap_report(results: list[DayResult]) -> list[dict]:
    """Days that cannot be settled, with everything that is missing."""
    gaps = []
    for result in results:
        missing_generation = not result.generation_present and bool(result.households)
        if result.missing or missing_generation:
            gaps.append(
                {
                    "day": result.day,
                    "missing_readings": result.missing,
                    "missing_generation": missing_generation,
                }
            )
    return gaps


def day_snapshot(result: DayResult) -> dict:
    """The complete input/ownership picture used to settle one day."""
    return {
        "day": result.day,
        "generation": result.generation,
        "generation_present": result.generation_present,
        "households": [
            {
                "household_id": h.household_id,
                "share": h.share,
                "consumption": h.consumption,
                "kwh": h.kwh,
                "meters": h.meters,
            }
            for h in result.households
        ],
        "unowned_meters": result.unowned_meters,
    }


def snapshot_json(result: DayResult) -> str:
    return json.dumps(day_snapshot(result), sort_keys=True, separators=(",", ":"))
