"""Settlement service: issuance, retroactive corrections, gap reporting."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any

from . import compute
from .compute import DayResult
from .db import write_tx
from .errors import Conflict, InvalidInput, MonthGap, NotFound


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _next_day(value: str) -> str:
    return (date.fromisoformat(value) + timedelta(days=1)).isoformat()


def _parse_day(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError) as exc:
        raise InvalidInput(f"invalid day {value!r}; expected YYYY-MM-DD") from exc


def _parse_month(value: str) -> str:
    if not isinstance(value, str) or len(value) != 7 or value[4] != "-":
        raise InvalidInput(f"invalid month {value!r}; expected YYYY-MM")
    try:
        year, number = int(value[:4]), int(value[5:])
    except ValueError as exc:
        raise InvalidInput(f"invalid month {value!r}") from exc
    if year < 1 or not 1 <= number <= 12:
        raise InvalidInput(f"invalid month {value!r}")
    return f"{year:04d}-{number:02d}"


# ---------------------------------------------------------------------------
# bookkeeping helpers
# ---------------------------------------------------------------------------


def _revision(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM state WHERE key = 'revision'").fetchone()
    return int(row["value"]) if row else 0


def _bump_revision(conn: sqlite3.Connection) -> int:
    conn.execute(
        "INSERT INTO state(key, value) VALUES ('revision', 1) "
        "ON CONFLICT(key) DO UPDATE SET value = value + 1"
    )
    return _revision(conn)


def _audit(conn: sqlite3.Connection, action: str, ref: str, detail: Any) -> None:
    conn.execute(
        "INSERT INTO audit_log(at, action, ref, detail) VALUES (?,?,?,?)",
        (utcnow(), action, ref, json.dumps(detail, sort_keys=True, default=str)),
    )


def _household_row(conn: sqlite3.Connection, household_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM households WHERE id = ?", (household_id,)).fetchone()
    if row is None:
        raise NotFound(f"household {household_id} not found")
    return row


def _meter_row(conn: sqlite3.Connection, meter_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM meters WHERE id = ?", (meter_id,)).fetchone()
    if row is None:
        raise NotFound(f"meter {meter_id} not found")
    return row


def _household_dict(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "share": row["share"], "name": row["name"]}


# ---------------------------------------------------------------------------
# households and meters
# ---------------------------------------------------------------------------


def create_household(
    conn: sqlite3.Connection, household_id: int | None, share: int, name: str | None
) -> dict:
    if share <= 0:
        raise InvalidInput("share must be a positive integer")
    with write_tx(conn):
        if household_id is None:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 AS n FROM households").fetchone()
            household_id = int(row["n"])
        if household_id <= 0:
            raise InvalidInput("household id must be positive")
        existing = conn.execute(
            "SELECT 1 FROM households WHERE id = ?", (household_id,)
        ).fetchone()
        if existing:
            raise Conflict(f"household {household_id} already exists")
        now = utcnow()
        conn.execute(
            "INSERT INTO households(id, share, name, created_at, updated_at) "
            "VALUES (?,?,?,?,?)",
            (household_id, share, name, now, now),
        )
        _audit(conn, "household.create", f"household:{household_id}",
               {"share": share, "name": name})
    return {"id": household_id, "share": share, "name": name}


def update_household(
    conn: sqlite3.Connection, household_id: int, share: int | None, name: str | None
) -> dict:
    with write_tx(conn):
        row = _household_row(conn, household_id)
        new_share = row["share"] if share is None else share
        new_name = row["name"] if name is None else name
        if new_share <= 0:
            raise InvalidInput("share must be a positive integer")
        if new_share != row["share"]:
            # Shares are not versioned.  The current share is used whenever a
            # day is (re)computed, so a share change surfaces as an adjustment
            # difference at the next issuance of every affected month.
            _bump_revision(conn)
            _audit(conn, "household.share", f"household:{household_id}",
                   {"from": row["share"], "to": new_share})
        conn.execute(
            "UPDATE households SET share = ?, name = ?, updated_at = ? WHERE id = ?",
            (new_share, new_name, utcnow(), household_id),
        )
    return {"id": household_id, "share": new_share, "name": new_name}


def list_households(conn: sqlite3.Connection) -> list[dict]:
    return [_household_dict(r) for r in conn.execute("SELECT * FROM households ORDER BY id")]


def create_meter(conn: sqlite3.Connection, label: str) -> dict:
    if not label or not label.strip():
        raise InvalidInput("meter label must not be empty")
    with write_tx(conn):
        existing = conn.execute("SELECT id FROM meters WHERE label = ?", (label,)).fetchone()
        if existing:
            raise Conflict(f"meter label {label!r} already exists")
        cur = conn.execute(
            "INSERT INTO meters(label, created_at) VALUES (?,?)", (label, utcnow())
        )
        meter_id = int(cur.lastrowid)
        _audit(conn, "meter.create", f"meter:{meter_id}", {"label": label})
    return {"id": meter_id, "label": label}


def list_meters(conn: sqlite3.Connection) -> list[dict]:
    result = []
    for row in conn.execute("SELECT * FROM meters ORDER BY id"):
        # The latest interval is the current owner: an open-ended interval has
        # no end date, and a closed interval closed on the latest date seen.
        owner = conn.execute(
            "SELECT household_id, start_date, end_date FROM ownerships "
            "WHERE meter_id = ? ORDER BY (end_date IS NULL) DESC, start_date DESC, id DESC "
            "LIMIT 1",
            (row["id"],),
        ).fetchone()
        result.append(
            {
                "id": row["id"],
                "label": row["label"],
                "current_ownership": dict(owner) if owner else None,
            }
        )
    return result


def meter_history(conn: sqlite3.Connection, meter_id: int) -> list[dict]:
    _meter_row(conn, meter_id)
    return [
        {
            "id": r["id"],
            "household_id": r["household_id"],
            "start_date": r["start_date"],
            "end_date": r["end_date"],
        }
        for r in conn.execute(
            "SELECT * FROM ownerships WHERE meter_id = ? ORDER BY start_date, id",
            (meter_id,),
        )
    ]


# ---------------------------------------------------------------------------
# ownership changes
# ---------------------------------------------------------------------------


def _interval_covering(
    conn: sqlite3.Connection, meter_id: int, day: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM ownerships WHERE meter_id = ? "
        "AND start_date <= ? AND (end_date IS NULL OR ? < end_date)",
        (meter_id, day, day),
    ).fetchone()


def _set_day_ownership(
    conn: sqlite3.Connection, meter_id: int, day: str, household_id: int | None
) -> bool:
    """Give exactly one day of one meter to a household (or to nobody)."""
    current = _interval_covering(conn, meter_id, day)
    if current is not None and current["household_id"] == household_id:
        return False
    if current is not None:
        start, end = current["start_date"], current["end_date"]
        conn.execute("DELETE FROM ownerships WHERE id = ?", (current["id"],))
        if start < day:
            conn.execute(
                "INSERT INTO ownerships(meter_id, household_id, start_date, end_date) "
                "VALUES (?,?,?,?)",
                (meter_id, current["household_id"], start, day),
            )
        following = _next_day(day)
        if end is None or following < end:
            conn.execute(
                "INSERT INTO ownerships(meter_id, household_id, start_date, end_date) "
                "VALUES (?,?,?,?)",
                (meter_id, current["household_id"], following, end),
            )
    if household_id is not None:
        conn.execute(
            "INSERT INTO ownerships(meter_id, household_id, start_date, end_date) "
            "VALUES (?,?,?,?)",
            (meter_id, household_id, day, _next_day(day)),
        )
    return True


def transfer_meter(
    conn: sqlite3.Connection, meter_id: int, household_id: int | None, effective_date: str
) -> dict:
    """Transfer a meter from ``effective_date``.

    The new household owns ``effective_date`` and everything after it.  Any
    ownership starting on or after that date is superseded and removed, so a
    retroactive transfer rewrites the future deterministically.  Corrections to
    already-settled days remain possible through :func:`correct_ownership_day`.
    """
    day = _parse_day(effective_date)
    with write_tx(conn):
        _meter_row(conn, meter_id)
        if household_id is not None:
            _household_row(conn, household_id)

        previous = _interval_covering(conn, meter_id, day)
        previous_household = previous["household_id"] if previous else None

        removed = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM ownerships WHERE meter_id = ? AND start_date >= ? "
                "ORDER BY start_date, id",
                (meter_id, day),
            )
        ]
        for row in removed:
            conn.execute("DELETE FROM ownerships WHERE id = ?", (row["id"],))

        if previous is not None and previous["id"] not in {r["id"] for r in removed}:
            conn.execute("DELETE FROM ownerships WHERE id = ?", (previous["id"],))
            if previous["start_date"] < day:
                conn.execute(
                    "INSERT INTO ownerships(meter_id, household_id, start_date, end_date) "
                    "VALUES (?,?,?,?)",
                    (meter_id, previous["household_id"], previous["start_date"], day),
                )

        if household_id is not None:
            conn.execute(
                "INSERT INTO ownerships(meter_id, household_id, start_date, end_date) "
                "VALUES (?,?,?, NULL)",
                (meter_id, household_id, day),
            )

        _bump_revision(conn)
        _audit(
            conn,
            "meter.transfer",
            f"meter:{meter_id}",
            {
                "effective_date": day,
                "household_id": household_id,
                "previous_household_id": previous_household,
                "removed_future_intervals": removed,
            },
        )
    return {
        "meter_id": meter_id,
        "effective_date": day,
        "household_id": household_id,
        "history": meter_history(conn, meter_id),
    }


def correct_ownership_day(
    conn: sqlite3.Connection, meter_id: int, day: str, household_id: int | None
) -> dict:
    """Retroactively set who owned the meter on a single day."""
    day = _parse_day(day)
    with write_tx(conn):
        _meter_row(conn, meter_id)
        if household_id is not None:
            _household_row(conn, household_id)
        before = _interval_covering(conn, meter_id, day)
        changed = _set_day_ownership(conn, meter_id, day, household_id)
        if changed:
            _bump_revision(conn)
            _audit(
                conn,
                "ownership.correct",
                f"meter:{meter_id}",
                {
                    "day": day,
                    "household_id": household_id,
                    "previous_household_id": before["household_id"] if before else None,
                },
            )
        return {"meter_id": meter_id, "day": day, "household_id": household_id,
                "changed": changed, "history": meter_history(conn, meter_id)}


# ---------------------------------------------------------------------------
# readings and generation
# ---------------------------------------------------------------------------


def set_reading(conn: sqlite3.Connection, meter_id: int, day: str, usage: int) -> dict:
    day = _parse_day(day)
    if usage < 0:
        raise InvalidInput("usage must be a non-negative integer")
    with write_tx(conn):
        _meter_row(conn, meter_id)
        old = conn.execute(
            "SELECT usage FROM readings WHERE meter_id = ? AND day = ?",
            (meter_id, day),
        ).fetchone()
        if old is not None and old["usage"] == usage:
            return {"meter_id": meter_id, "day": day, "usage": usage, "changed": False}
        conn.execute(
            "INSERT INTO readings(meter_id, day, usage, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(meter_id, day) DO UPDATE SET usage = excluded.usage, "
            "updated_at = excluded.updated_at",
            (meter_id, day, usage, utcnow()),
        )
        _bump_revision(conn)
        _audit(
            conn,
            "reading.set",
            f"meter:{meter_id}",
            {"day": day, "from": old["usage"] if old else None, "to": usage},
        )
    return {"meter_id": meter_id, "day": day, "usage": usage, "changed": True}


def set_generation(conn: sqlite3.Connection, day: str, generation: int) -> dict:
    day = _parse_day(day)
    if generation < 0:
        raise InvalidInput("generation must be a non-negative integer")
    with write_tx(conn):
        old = conn.execute(
            "SELECT generation FROM generation WHERE day = ?", (day,)
        ).fetchone()
        if old is not None and old["generation"] == generation:
            return {"day": day, "generation": generation, "changed": False}
        conn.execute(
            "INSERT INTO generation(day, generation, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(day) DO UPDATE SET generation = excluded.generation, "
            "updated_at = excluded.updated_at",
            (day, generation, utcnow()),
        )
        _bump_revision(conn)
        _audit(conn, "generation.set", f"day:{day}",
               {"from": old["generation"] if old else None, "to": generation})
    return {"day": day, "generation": generation, "changed": True}


def get_readings(
    conn: sqlite3.Connection, meter_id: int, start: str, end: str
) -> list[dict]:
    _meter_row(conn, meter_id)
    rows = conn.execute(
        "SELECT day, usage, updated_at FROM readings WHERE meter_id = ? "
        "AND day >= ? AND day <= ? ORDER BY day",
        (meter_id, _parse_day(start), _parse_day(end)),
    )
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# month inspection
# ---------------------------------------------------------------------------


def _warning_days(results: list[DayResult]) -> list[dict]:
    """Days with no recorded generation where there was nothing to allocate.

    These settle at zero, but are reported so a forgotten generation entry on
    a day with no consumption is still visible.
    """
    return [
        {"day": r.day, "warning": "generation_missing_no_consumption"}
        for r in results
        if not r.generation_present and not r.households
    ]


def month_gaps(conn: sqlite3.Connection, month: str) -> dict:
    month = _parse_month(month)
    results = compute.load_month(conn, month)
    gaps = compute.gap_report(results)
    totals = {str(h.household_id): 0 for r in results for h in r.households}
    for r in results:
        for h in r.households:
            totals[str(h.household_id)] += h.kwh
    return {
        "month": month,
        "settleable": not gaps,
        "gaps": gaps,
        "warnings": _warning_days(results),
        "projected_totals": totals,
    }


def month_preview(conn: sqlite3.Connection, month: str) -> dict:
    month = _parse_month(month)
    results = compute.load_month(conn, month)
    gaps = compute.gap_report(results)
    base = conn.execute(
        "SELECT id FROM documents WHERE period_month = ? AND kind = 'base'",
        (month,),
    ).fetchone()
    days = []
    for r in results:
        days.append(
            {
                "day": r.day,
                "generation": r.generation,
                "settleable": r.settleable,
                "households": [
                    {"household_id": h.household_id, "share": h.share,
                     "consumption": h.consumption, "kwh": h.kwh}
                    for h in r.households
                ],
                "unowned_meters": [m["meter_id"] for m in r.unowned_meters],
                "missing_readings": r.missing,
            }
        )
    return {
        "month": month,
        "has_base_document": base is not None,
        "base_document_id": base["id"] if base else None,
        "settleable": not gaps,
        "gaps": gaps,
        "warnings": _warning_days(results),
        "days": days,
    }


# ---------------------------------------------------------------------------
# issuance
# ---------------------------------------------------------------------------


def _fingerprint(month: str) -> str:
    payload = json.dumps({"action": "issue", "month": month}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _posted_totals(conn: sqlite3.Connection, month: str) -> dict[int, int]:
    rows = conn.execute(
        "SELECT dl.household_id as household_id, SUM(dl.kwh) AS total "
        "FROM document_lines dl JOIN documents d ON d.id = dl.document_id "
        "WHERE d.period_month = ? GROUP BY dl.household_id",
        (month,),
    )
    return {int(r["household_id"]): int(r["total"]) for r in rows}


def _base_day_totals(conn: sqlite3.Connection, month: str) -> dict[tuple[int, str], int]:
    rows = conn.execute(
        "SELECT bdl.household_id AS household_id, bdl.day AS day, bdl.kwh AS kwh "
        "FROM base_day_lines bdl JOIN documents d ON d.id = bdl.document_id "
        "WHERE d.period_month = ? AND d.kind = 'base'",
        (month,),
    )
    return {(int(r["household_id"]), r["day"]): int(r["kwh"]) for r in rows}


def _prior_day_totals(
    conn: sqlite3.Connection, month: str
) -> tuple[dict[tuple[int, str], int], dict[tuple[int, str], int]]:
    """Latest value per (household, day) and the adjustment part of it."""
    base = _base_day_totals(conn, month)
    latest = dict(base)
    adjustment = {(h, d): 0 for (h, d) in base}
    rows = conn.execute(
        "SELECT adl.household_id AS household_id, adl.day AS day, "
        "       adl.new_kwh AS new_kwh, adl.delta_kwh AS delta_kwh "
        "FROM adjustment_day_lines adl JOIN documents d ON d.id = adl.document_id "
        "WHERE d.period_month = ? ORDER BY d.id",
        (month,),
    )
    for r in rows:
        key = (int(r["household_id"]), r["day"])
        latest[key] = int(r["new_kwh"])
        adjustment[key] = adjustment.get(key, 0) + int(r["delta_kwh"])
    return latest, adjustment


def _document_dict(conn: sqlite3.Connection, document_id: int) -> dict:
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    if doc is None:
        raise NotFound(f"document {document_id} not found")
    lines = [
        {
            "household_id": r["household_id"],
            "kwh": r["kwh"],
            "posted_total_before": r["posted_total"],
            "current_total": r["current_total"],
            "day_count": r["day_count"],
            "name": r["name"],
        }
        for r in conn.execute(
            "SELECT dl.*, h.name AS name FROM document_lines dl "
            "LEFT JOIN households h ON h.id = dl.household_id "
            "WHERE dl.document_id = ? ORDER BY dl.household_id",
            (document_id,),
        )
    ]
    return {
        "id": doc["id"],
        "kind": doc["kind"],
        "month": doc["period_month"],
        "issued_at": doc["issued_at"],
        "total_kwh": doc["total_kwh"],
        "input_revision": doc["input_revision"],
        "lines": lines,
    }


def _insert_document(
    conn: sqlite3.Connection,
    batch_id: int,
    kind: str,
    month: str,
    totals: dict[int, int],
    posted: dict[int, int],
    day_counts: dict[int, int],
    results_by_day: dict[str, DayResult],
    revision: int,
) -> int:
    total = sum(totals.values())
    cur = conn.execute(
        "INSERT INTO documents(batch_id, kind, period_month, issued_at, total_kwh, "
        "input_revision) VALUES (?,?,?,?,?,?)",
        (batch_id, kind, month, utcnow(), total, revision),
    )
    document_id = int(cur.lastrowid)
    for household_id, kwh in sorted(totals.items()):
        conn.execute(
            "INSERT INTO document_lines(document_id, household_id, kwh, posted_total, "
            "current_total, day_count) VALUES (?,?,?,?,?,?)",
            (document_id, household_id, kwh, posted.get(household_id, 0),
             kwh + posted.get(household_id, 0), day_counts.get(household_id, 0)),
        )
    for day, result in results_by_day.items():
        conn.execute(
            "INSERT INTO document_day_snapshots(document_id, day, generation, snapshot) "
            "VALUES (?,?,?,?)",
            (document_id, day, result.generation, compute.snapshot_json(result)),
        )
    return document_id


def issue_month(
    conn: sqlite3.Connection, month: str, idempotency_key: str | None
) -> dict:
    """Issue the base statement, or a net-difference adjustment, for a month.

    The whole read-compute-write runs under ``BEGIN IMMEDIATE``: a concurrent
    correction is either committed before the snapshot (and is therefore part
    of this document) or blocked until after commit (and is therefore picked up
    by the next issuance).  It can never be silently skipped.
    """
    month = _parse_month(month)
    fingerprint = _fingerprint(month)

    with write_tx(conn):
        if idempotency_key is not None:
            prior = conn.execute(
                "SELECT * FROM issuance_batches WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if prior is not None:
                if prior["request_fingerprint"] != fingerprint:
                    raise Conflict(
                        "idempotency key was already used for a different request"
                    )
                if prior["result_kind"] == "no_change":
                    return {
                        "month": month,
                        "result": "no_change",
                        "document": None,
                        "replayed": True,
                    }
                doc_row = conn.execute(
                    "SELECT id FROM documents WHERE batch_id = ? ORDER BY id LIMIT 1",
                    (prior["id"],),
                ).fetchone()
                return {
                    "month": month,
                    "result": prior["result_kind"],
                    "document": _document_dict(conn, doc_row["id"]),
                    "replayed": True,
                }

        results = compute.load_month(conn, month)
        gaps = compute.gap_report(results)
        if gaps:
            raise MonthGap(
                {
                    "month": month,
                    "settleable": False,
                    "gaps": gaps,
                    "warnings": _warning_days(results),
                }
            )

        base_doc = conn.execute(
            "SELECT id FROM documents WHERE period_month = ? AND kind = 'base'",
            (month,),
        ).fetchone()

        revision = _revision(conn)
        if base_doc is None:
            return _issue_base(conn, month, idempotency_key, results, revision)
        return _issue_adjustment(conn, month, idempotency_key, results, revision)


def _issue_base(
    conn: sqlite3.Connection,
    month: str,
    idempotency_key: str | None,
    results: list[DayResult],
    revision: int,
) -> dict:
    totals: dict[int, int] = {}
    day_values: dict[tuple[int, str], int] = {}
    day_counts: dict[int, int] = {}
    for r in results:
        for h in r.households:
            totals[h.household_id] = totals.get(h.household_id, 0) + h.kwh
            day_values[(h.household_id, r.day)] = h.kwh
            day_counts[h.household_id] = day_counts.get(h.household_id, 0) + 1

    cur = conn.execute(
        "INSERT INTO issuance_batches(month, idempotency_key, request_fingerprint, "
        "created_at, input_revision, result_kind) VALUES (?,?,?,?,?,'base')",
        (month, idempotency_key, _fingerprint(month), utcnow(), revision),
    )
    batch_id = int(cur.lastrowid)
    document_id = _insert_document(
        conn, batch_id, "base", month, totals, {}, day_counts,
        {r.day: r for r in results}, revision,
    )
    for (household_id, day), kwh in sorted(day_values.items()):
        conn.execute(
            "INSERT INTO base_day_lines(document_id, household_id, day, kwh) "
            "VALUES (?,?,?,?)",
            (document_id, household_id, day, kwh),
        )
    _audit(conn, "document.base", f"document:{document_id}",
           {"month": month, "households": len(totals), "total_kwh": sum(totals.values())})
    return {
        "month": month,
        "result": "base",
        "document": _document_dict(conn, document_id),
        "replayed": False,
    }


def _issue_adjustment(
    conn: sqlite3.Connection,
    month: str,
    idempotency_key: str | None,
    results: list[DayResult],
    revision: int,
) -> dict:
    posted = _posted_totals(conn, month)
    previous_by_day, prior_adjustment_by_day = _prior_day_totals(conn, month)
    base_by_day = _base_day_totals(conn, month)

    new_by_day: dict[tuple[int, str], int] = {}
    for r in results:
        for h in r.households:
            new_by_day[(h.household_id, r.day)] = h.kwh

    households = set(posted) | {h for (h, _) in new_by_day} | {
        h for (h, _) in previous_by_day
    }
    new_totals = {h: 0 for h in households}
    for (h, _day), value in new_by_day.items():
        new_totals[h] += value

    deltas = {h: new_totals.get(h, 0) - posted.get(h, 0) for h in households}
    nonzero = sorted(h for h, d in deltas.items() if d != 0)

    all_days = sorted({day for (_h, day) in previous_by_day} | {
        day for (_h, day) in new_by_day
    })
    changed_days = sorted(
        day
        for day in all_days
        if any(
            previous_by_day.get((h, day), 0) != new_by_day.get((h, day), 0)
            for h in households
        )
    )
    # Households whose days changed, even if the changes cancel out across the
    # month.  They get a line with a net of zero so the audit trail shows both
    # the source days and the fact that no compensation is due.
    affected = sorted(
        h
        for h in households
        if any(
            previous_by_day.get((h, day), 0) != new_by_day.get((h, day), 0)
            for day in changed_days
        )
    )
    changed_day_counts = {
        h: sum(1 for day in changed_days
               if previous_by_day.get((h, day), 0) != new_by_day.get((h, day), 0))
        for h in affected
    }

    cur = conn.execute(
        "INSERT INTO issuance_batches(month, idempotency_key, request_fingerprint, "
        "created_at, input_revision, result_kind) VALUES (?,?,?,?,?,?)",
        (
            month,
            idempotency_key,
            _fingerprint(month),
            utcnow(),
            revision,
            "adjustment" if affected else "no_change",
        ),
    )
    batch_id = int(cur.lastrowid)

    if not affected:
        _audit(conn, "document.no_change", f"month:{month}",
               {"month": month, "revision": revision})
        return {"month": month, "result": "no_change", "document": None,
                "replayed": False}

    document_id = _insert_document(
        conn, batch_id, "adjustment", month,
        {h: deltas[h] for h in affected},
        posted, changed_day_counts,
        {r.day: r for r in results if r.day in changed_days}, revision,
    )

    for h in affected:
        for day in changed_days:
            previous = previous_by_day.get((h, day), 0)
            new = new_by_day.get((h, day), 0)
            if previous == new:
                continue
            conn.execute(
                "INSERT INTO adjustment_day_lines(document_id, household_id, day, "
                "base_kwh, prior_adjustment_kwh, previous_kwh, new_kwh, delta_kwh) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    document_id,
                    h,
                    day,
                    base_by_day.get((h, day), 0),
                    prior_adjustment_by_day.get((h, day), 0),
                    previous,
                    new,
                    new - previous,
                ),
            )

    _audit(conn, "document.adjustment", f"document:{document_id}",
           {"month": month, "affected_households": affected,
            "net_changes": {str(h): deltas[h] for h in nonzero},
            "changed_days": changed_days, "revision": revision})
    return {
        "month": month,
        "result": "adjustment",
        "document": _document_dict(conn, document_id),
        "replayed": False,
    }


# ---------------------------------------------------------------------------
# queries
# ---------------------------------------------------------------------------


def list_documents(conn: sqlite3.Connection, month: str, household_id: int | None = None) -> list[dict]:
    month = _parse_month(month)
    rows = conn.execute(
        "SELECT * FROM documents WHERE period_month = ? ORDER BY id", (month,)
    )
    docs = []
    for doc in rows:
        entry = {
            "id": doc["id"],
            "kind": doc["kind"],
            "month": doc["period_month"],
            "issued_at": doc["issued_at"],
            "total_kwh": doc["total_kwh"],
        }
        if household_id is not None:
            line = conn.execute(
                "SELECT kwh FROM document_lines WHERE document_id = ? AND household_id = ?",
                (doc["id"], household_id),
            ).fetchone()
            entry["kwh"] = line["kwh"] if line else 0
        docs.append(entry)
    return docs


def document_detail(conn: sqlite3.Connection, document_id: int) -> dict:
    detail = _document_dict(conn, document_id)
    if detail["kind"] == "base":
        detail["days"] = [
            {"day": r["day"], "household_id": r["household_id"], "kwh": r["kwh"]}
            for r in conn.execute(
                "SELECT day, household_id, kwh FROM base_day_lines "
                "WHERE document_id = ? ORDER BY day, household_id",
                (document_id,),
            )
        ]
    else:
        month = detail["month"]
        base_doc = conn.execute(
            "SELECT id FROM documents WHERE period_month = ? AND kind = 'base'",
            (month,),
        ).fetchone()
        detail["base_document_id"] = base_doc["id"] if base_doc else None
        rows = conn.execute(
            "SELECT adl.*, h.name AS name, "
            "(SELECT snapshot FROM document_day_snapshots s "
            " WHERE s.document_id = adl.document_id AND s.day = adl.day) AS snapshot "
            "FROM adjustment_day_lines adl "
            "LEFT JOIN households h ON h.id = adl.household_id "
            "WHERE adl.document_id = ? ORDER BY adl.household_id, adl.day",
            (document_id,),
        )
        days = []
        for r in rows:
            snapshot = json.loads(r["snapshot"]) if r["snapshot"] else None
            ownership_used = None
            consumption = None
            if snapshot:
                for hh in snapshot["households"]:
                    if hh["household_id"] == r["household_id"]:
                        ownership_used = hh["meters"]
                        consumption = hh["consumption"]
                        break
            if ownership_used is None:
                # This household is no longer part of the day's recomputed
                # allocation (e.g. the meter moved to someone else).  Show
                # the ownership the previous settlement of that day used.
                prior_snap = conn.execute(
                    "SELECT s.snapshot FROM document_day_snapshots s "
                    "JOIN documents d ON d.id = s.document_id "
                    "WHERE d.period_month = ? AND s.day = ? AND d.id < ? "
                    "ORDER BY d.id DESC LIMIT 1",
                    (month, r["day"], document_id),
                ).fetchone()
                if prior_snap is not None:
                    prior = json.loads(prior_snap["snapshot"])
                    for hh in prior["households"]:
                        if hh["household_id"] == r["household_id"]:
                            ownership_used = hh["meters"]
                            consumption = hh["consumption"]
                            break
            now_ownership = []
            for meter in ownership_used or []:
                current = conn.execute(
                    "SELECT household_id, start_date, end_date FROM ownerships "
                    "WHERE meter_id = ? AND start_date <= ? "
                    "AND (end_date IS NULL OR ? < end_date)",
                    (meter["meter_id"], r["day"], r["day"]),
                ).fetchone()
                now_ownership.append(
                    {
                        "meter_id": meter["meter_id"],
                        "label": meter["label"],
                        "household_id_then": meter["household_id"],
                        "household_id_now": (
                            current["household_id"] if current else None
                        ),
                    }
                )
            days.append(
                {
                    "household_id": r["household_id"],
                    "name": r["name"],
                    "day": r["day"],
                    "base_kwh": r["base_kwh"],
                    "prior_adjustment_kwh": r["prior_adjustment_kwh"],
                    "previous_kwh": r["previous_kwh"],
                    "new_kwh": r["new_kwh"],
                    "delta_kwh": r["delta_kwh"],
                    "consumption": consumption,
                    "meters_used": ownership_used,
                    "ownership_now": now_ownership,
                    "generation": snapshot["generation"] if snapshot else None,
                }
            )
        detail["days"] = days
        detail["day_snapshots"] = {
            r["day"]: json.loads(r["snapshot"])
            for r in conn.execute(
                "SELECT day, snapshot FROM document_day_snapshots WHERE document_id = ? "
                "ORDER BY day",
                (document_id,),
            )
        }
    return detail


def household_adjustments(conn: sqlite3.Connection, household_id: int) -> list[dict]:
    """Every adjustment that touches a household, newest first, with its days.

    A household that has moved out keeps its own rows; nothing is transferred
    to the household that took over the meter.
    """
    _household_row(conn, household_id)
    docs = conn.execute(
        "SELECT DISTINCT d.* FROM documents d "
        "JOIN adjustment_day_lines adl ON adl.document_id = d.id "
        "WHERE d.kind = 'adjustment' AND adl.household_id = ? "
        "ORDER BY d.id DESC",
        (household_id,),
    ).fetchall()
    result = []
    for doc in docs:
        days = [
            {
                "day": r["day"],
                "base_kwh": r["base_kwh"],
                "prior_adjustment_kwh": r["prior_adjustment_kwh"],
                "previous_kwh": r["previous_kwh"],
                "new_kwh": r["new_kwh"],
                "delta_kwh": r["delta_kwh"],
            }
            for r in conn.execute(
                "SELECT day, base_kwh, prior_adjustment_kwh, previous_kwh, new_kwh, "
                "delta_kwh FROM adjustment_day_lines WHERE document_id = ? "
                "AND household_id = ? ORDER BY day",
                (doc["id"], household_id),
            )
        ]
        line = conn.execute(
            "SELECT kwh, posted_total, current_total FROM document_lines "
            "WHERE document_id = ? AND household_id = ?",
            (doc["id"], household_id),
        ).fetchone()
        base_doc = conn.execute(
            "SELECT id FROM documents WHERE period_month = ? AND kind = 'base'",
            (doc["period_month"],),
        ).fetchone()
        result.append(
            {
                "document_id": doc["id"],
                "month": doc["period_month"],
                "issued_at": doc["issued_at"],
                "base_document_id": base_doc["id"] if base_doc else None,
                "delta_kwh": line["kwh"] if line else 0,
                "posted_total_before": line["posted_total"] if line else 0,
                "current_total": line["current_total"] if line else 0,
                "days": days,
            }
        )
    return result


def household_statement(conn: sqlite3.Connection, household_id: int, month: str) -> dict:
    month = _parse_month(month)
    _household_row(conn, household_id)
    docs = list_documents(conn, month, household_id=household_id)
    base = sum(d["kwh"] for d in docs if d["kind"] == "base")
    adjustments = sum(d["kwh"] for d in docs if d["kind"] == "adjustment")
    return {
        "household_id": household_id,
        "month": month,
        "base_kwh": base,
        "adjustment_kwh": adjustments,
        "net_kwh": base + adjustments,
        "documents": docs,
    }


def audit_entries(conn: sqlite3.Connection, ref: str | None, limit: int = 200) -> list[dict]:
    if ref:
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE ref = ? ORDER BY id DESC LIMIT ?",
            (ref, limit),
        )
    else:
        rows = conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
        )
    return [
        {"id": r["id"], "at": r["at"], "action": r["action"], "ref": r["ref"],
         "detail": json.loads(r["detail"])}
        for r in rows
    ]
