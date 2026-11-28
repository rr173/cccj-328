"""SQLite storage: schema, connections and transaction helpers.

All writes go through :func:`write_tx`, which issues ``BEGIN IMMEDIATE``.  That
takes SQLite's write lock before the first read, so a statement that settles a
month sees a stable, current snapshot of every reading and ownership row.  A
correction racing with issuance is therefore serialised either just before the
snapshot (and included in this document) or just after the commit (and left in
the database, where the next issuance picks it up as a net difference).  Either
way nothing is lost and nothing is compensated twice.

Issued documents are append-only: triggers reject UPDATE and DELETE.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "settlement.sqlite3"


def connect(db_path: str | os.PathLike[str]) -> sqlite3.Connection:
    # One connection per request; FastAPI may hand the generator's close to a
    # different worker thread than the one that created it, so thread affinity
    # must be off.  Concurrent writers are still serialised by SQLite itself.
    conn = sqlite3.connect(
        str(db_path), timeout=30.0, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection):
    """Serialise a read-compute-write unit against every other writer."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def read_tx(conn: sqlite3.Connection):
    """Give a multi-statement read one consistent snapshot.

    Without this, each ``SELECT`` on an autocommit connection gets its own
    snapshot and a report could mix pre- and post-correction data.
    """
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        conn.execute("COMMIT")


SCHEMA = """
CREATE TABLE IF NOT EXISTS households (
    id          INTEGER PRIMARY KEY CHECK (id > 0),
    share       INTEGER NOT NULL CHECK (share > 0),
    name        TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meters (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL
);

-- Half-open ownership intervals [start_date, end_date).  end_date NULL means
-- the interval is still open.  No two intervals of one meter may overlap; a
-- trigger enforces it in addition to the application logic.
CREATE TABLE IF NOT EXISTS ownerships (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    meter_id     INTEGER NOT NULL REFERENCES meters(id) ON DELETE CASCADE,
    household_id INTEGER REFERENCES households(id),
    start_date   TEXT NOT NULL,
    end_date     TEXT,
    CHECK (end_date IS NULL OR start_date < end_date)
);
CREATE INDEX IF NOT EXISTS ownerships_meter_start
    ON ownerships(meter_id, start_date);
CREATE INDEX IF NOT EXISTS ownerships_lookup
    ON ownerships(start_date, end_date);

CREATE TRIGGER IF NOT EXISTS ownerships_no_overlap_insert
BEFORE INSERT ON ownerships
BEGIN
    SELECT RAISE(ABORT, 'overlapping ownership interval')
    WHERE EXISTS (
        SELECT 1 FROM ownerships o
        WHERE o.meter_id = NEW.meter_id
          AND NEW.start_date < COALESCE(o.end_date, '9999-12-31')
          AND o.start_date < COALESCE(NEW.end_date, '9999-12-31')
    );
END;

CREATE TRIGGER IF NOT EXISTS ownerships_no_overlap_update
BEFORE UPDATE ON ownerships
BEGIN
    SELECT RAISE(ABORT, 'overlapping ownership interval')
    WHERE EXISTS (
        SELECT 1 FROM ownerships o
        WHERE o.meter_id = NEW.meter_id
          AND o.id <> NEW.id
          AND NEW.start_date < COALESCE(o.end_date, '9999-12-31')
          AND o.start_date < COALESCE(NEW.end_date, '9999-12-31')
    );
END;

-- One row per metering point per local calendar day.  The absence of a row is
-- a missing reading; a row with usage 0 is a reading of zero.
CREATE TABLE IF NOT EXISTS readings (
    meter_id   INTEGER NOT NULL REFERENCES meters(id) ON DELETE CASCADE,
    day        TEXT NOT NULL,
    usage      INTEGER NOT NULL CHECK (usage >= 0),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (meter_id, day)
);
CREATE INDEX IF NOT EXISTS readings_day ON readings(day);

CREATE TABLE IF NOT EXISTS generation (
    day        TEXT PRIMARY KEY,
    generation INTEGER NOT NULL CHECK (generation >= 0),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT NOT NULL,
    action  TEXT NOT NULL,
    ref     TEXT NOT NULL,
    detail  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_log_ref ON audit_log(ref, id);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

-- One row per issuance request.  ``idempotency_key`` makes retries safe.
CREATE TABLE IF NOT EXISTS issuance_batches (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    month               TEXT NOT NULL,
    idempotency_key     TEXT UNIQUE,
    request_fingerprint TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    input_revision      INTEGER NOT NULL,
    result_kind         TEXT NOT NULL CHECK (result_kind IN ('base', 'adjustment', 'no_change'))
);

-- Issued documents are append-only.  'base' is the one original monthly
-- statement; 'adjustment' is a retroactive difference statement.  Amounts are
-- kilowatt-hours of quota, not money; this service does not handle billing.
CREATE TABLE IF NOT EXISTS documents (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id       INTEGER NOT NULL REFERENCES issuance_batches(id),
    kind           TEXT NOT NULL CHECK (kind IN ('base', 'adjustment')),
    period_month   TEXT NOT NULL,
    issued_at      TEXT NOT NULL,
    total_kwh      INTEGER NOT NULL,
    input_revision INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS documents_one_base_per_month
    ON documents(period_month) WHERE kind = 'base';
CREATE INDEX IF NOT EXISTS documents_month ON documents(period_month);
CREATE INDEX IF NOT EXISTS documents_batch ON documents(batch_id);

CREATE TABLE IF NOT EXISTS document_lines (
    document_id   INTEGER NOT NULL REFERENCES documents(id),
    household_id  INTEGER NOT NULL REFERENCES households(id),
    kwh           INTEGER NOT NULL,
    posted_total  INTEGER NOT NULL,
    current_total INTEGER NOT NULL,
    day_count     INTEGER NOT NULL,
    PRIMARY KEY (document_id, household_id)
);
CREATE INDEX IF NOT EXISTS document_lines_household
    ON document_lines(household_id, document_id);

CREATE TABLE IF NOT EXISTS base_day_lines (
    document_id  INTEGER NOT NULL REFERENCES documents(id),
    household_id INTEGER NOT NULL,
    day          TEXT NOT NULL,
    kwh          INTEGER NOT NULL CHECK (kwh >= 0),
    PRIMARY KEY (document_id, household_id, day)
);
CREATE INDEX IF NOT EXISTS base_day_lines_day
    ON base_day_lines(document_id, day);

CREATE TABLE IF NOT EXISTS adjustment_day_lines (
    document_id             INTEGER NOT NULL REFERENCES documents(id),
    household_id            INTEGER NOT NULL,
    day                     TEXT NOT NULL,
    base_kwh                INTEGER NOT NULL CHECK (base_kwh >= 0),
    prior_adjustment_kwh    INTEGER NOT NULL,
    previous_kwh            INTEGER NOT NULL,
    new_kwh                 INTEGER NOT NULL CHECK (new_kwh >= 0),
    delta_kwh               INTEGER NOT NULL,
    PRIMARY KEY (document_id, household_id, day)
);
CREATE INDEX IF NOT EXISTS adjustment_day_lines_day
    ON adjustment_day_lines(document_id, day);

-- Immutable snapshot of the inputs and ownership used for a day of a document.
CREATE TABLE IF NOT EXISTS document_day_snapshots (
    document_id INTEGER NOT NULL REFERENCES documents(id),
    day         TEXT NOT NULL,
    generation  INTEGER NOT NULL,
    snapshot    TEXT NOT NULL,
    PRIMARY KEY (document_id, day)
);

CREATE TRIGGER IF NOT EXISTS documents_no_update
BEFORE UPDATE ON documents
BEGIN SELECT RAISE(ABORT, 'issued documents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS documents_no_delete
BEFORE DELETE ON documents
BEGIN SELECT RAISE(ABORT, 'issued documents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS document_lines_no_update
BEFORE UPDATE ON document_lines
BEGIN SELECT RAISE(ABORT, 'issued documents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS document_lines_no_delete
BEFORE DELETE ON document_lines
BEGIN SELECT RAISE(ABORT, 'issued documents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS base_day_lines_no_update
BEFORE UPDATE ON base_day_lines
BEGIN SELECT RAISE(ABORT, 'issued documents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS base_day_lines_no_delete
BEFORE DELETE ON base_day_lines
BEGIN SELECT RAISE(ABORT, 'issued documents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS adjustment_day_lines_no_update
BEFORE UPDATE ON adjustment_day_lines
BEGIN SELECT RAISE(ABORT, 'issued documents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS adjustment_day_lines_no_delete
BEFORE DELETE ON adjustment_day_lines
BEGIN SELECT RAISE(ABORT, 'issued documents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS document_day_snapshots_no_update
BEFORE UPDATE ON document_day_snapshots
BEGIN SELECT RAISE(ABORT, 'issued documents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS document_day_snapshots_no_delete
BEFORE DELETE ON document_day_snapshots
BEGIN SELECT RAISE(ABORT, 'issued documents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS batches_no_update
BEFORE UPDATE ON issuance_batches
BEGIN SELECT RAISE(ABORT, 'issuance batches are immutable'); END;
CREATE TRIGGER IF NOT EXISTS batches_no_delete
BEFORE DELETE ON issuance_batches
BEGIN SELECT RAISE(ABORT, 'issuance batches are immutable'); END;
"""


def init_db(db_path: str | os.PathLike[str]) -> None:
    path = Path(db_path)
    if str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()
