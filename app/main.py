"""FastAPI application for community solar quota settlement.

This service settles quota only (kilowatt-hours credited to households).  It
does not accept, compute or store electricity payments.
"""

from __future__ import annotations

import os
import sqlite3
from typing import Iterator

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse

from . import service
from .db import DEFAULT_DB_PATH, connect, init_db, read_tx
from .errors import Conflict, InvalidInput, MonthGap, NotFound
from .models import (
    GenerationUpsert,
    HouseholdPatch,
    HouseholdUpsert,
    IssueRequest,
    MeterCreate,
    OwnershipCorrectionRequest,
    ReadingUpsert,
    TransferRequest,
)


def _db_path() -> str:
    return os.environ.get("SETTLEMENT_DB", str(DEFAULT_DB_PATH))


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or _db_path()
    init_db(path)

    app = FastAPI(
        title="Community Solar Quota Settlement",
        version="1.0.0",
        description=(
            "Settles community generation quota per household per local "
            "calendar day.  Append-only monthly documents plus net-difference "
            "adjustments.  Does not handle electricity payments."
        ),
    )
    app.state.db_path = path

    def get_conn() -> Iterator[sqlite3.Connection]:
        conn = connect(app.state.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def read_conn(
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> Iterator[sqlite3.Connection]:
        with read_tx(conn):
            yield conn

    # -- error mapping ----------------------------------------------------

    @app.exception_handler(NotFound)
    async def _not_found(_: Request, exc: NotFound):
        return JSONResponse(status_code=404, content={"error": "not_found", "detail": str(exc)})

    @app.exception_handler(Conflict)
    async def _conflict(_: Request, exc: Conflict):
        return JSONResponse(status_code=409, content={"error": "conflict", "detail": str(exc)})

    @app.exception_handler(InvalidInput)
    async def _invalid(_: Request, exc: InvalidInput):
        return JSONResponse(status_code=422, content={"error": "invalid_input", "detail": str(exc)})

    @app.exception_handler(MonthGap)
    async def _gap(_: Request, exc: MonthGap):
        return JSONResponse(
            status_code=409,
            content={"error": "month_not_settleable", **exc.gaps},
        )

    @app.exception_handler(sqlite3.IntegrityError)
    async def _integrity(_: Request, exc: sqlite3.IntegrityError):
        return JSONResponse(
            status_code=409,
            content={"error": "conflict", "detail": str(exc)},
        )

    # -- health -----------------------------------------------------------

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    # -- households -------------------------------------------------------

    @app.put("/households/{household_id}")
    def put_household(
        household_id: int,
        body: HouseholdUpsert,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return service.create_household(conn, household_id, body.share, body.name)

    @app.patch("/households/{household_id}")
    def patch_household(
        household_id: int,
        body: HouseholdPatch,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return service.update_household(conn, household_id, body.share, body.name)

    @app.get("/households")
    def get_households(conn: sqlite3.Connection = Depends(read_conn)) -> list[dict]:
        return service.list_households(conn)

    # -- meters -----------------------------------------------------------

    @app.post("/meters", status_code=201)
    def post_meter(
        body: MeterCreate, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        return service.create_meter(conn, body.label)

    @app.get("/meters")
    def get_meters(conn: sqlite3.Connection = Depends(read_conn)) -> list[dict]:
        return service.list_meters(conn)

    @app.get("/meters/{meter_id}/ownership")
    def get_ownership(
        meter_id: int, conn: sqlite3.Connection = Depends(read_conn)
    ) -> list[dict]:
        return service.meter_history(conn, meter_id)

    @app.post("/meters/{meter_id}/transfer")
    def post_transfer(
        meter_id: int,
        body: TransferRequest,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return service.transfer_meter(
            conn, meter_id, body.household_id, body.effective_date
        )

    @app.post("/meters/{meter_id}/ownership-correction")
    def post_ownership_correction(
        meter_id: int,
        body: OwnershipCorrectionRequest,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return service.correct_ownership_day(
            conn, meter_id, body.day, body.household_id
        )

    @app.get("/meters/{meter_id}/readings")
    def get_readings(
        meter_id: int,
        start: str = Query(...),
        end: str = Query(...),
        conn: sqlite3.Connection = Depends(read_conn),
    ) -> list[dict]:
        return service.get_readings(conn, meter_id, start, end)

    @app.put("/meters/{meter_id}/readings/{day}")
    def put_reading(
        meter_id: int,
        day: str,
        body: ReadingUpsert,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return service.set_reading(conn, meter_id, day, body.usage)

    # -- generation -------------------------------------------------------

    @app.put("/generation/{day}")
    def put_generation(
        day: str,
        body: GenerationUpsert,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return service.set_generation(conn, day, body.generation)

    # -- month inspection -------------------------------------------------

    @app.get("/months/{month}/gaps")
    def get_gaps(month: str, conn: sqlite3.Connection = Depends(read_conn)) -> dict:
        return service.month_gaps(conn, month)

    @app.get("/months/{month}/preview")
    def get_preview(month: str, conn: sqlite3.Connection = Depends(read_conn)) -> dict:
        return service.month_preview(conn, month)

    @app.get("/months/{month}/documents")
    def get_documents(
        month: str,
        household_id: int | None = Query(default=None),
        conn: sqlite3.Connection = Depends(read_conn),
    ) -> list[dict]:
        return service.list_documents(conn, month, household_id)

    @app.post("/months/{month}/issue")
    def post_issue(
        month: str,
        body: IssueRequest | None = None,
        idempotency_key: str | None = Header(default=None),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        key = idempotency_key or (body.idempotency_key if body else None)
        return service.issue_month(conn, month, key)

    # -- documents and statements -----------------------------------------

    @app.get("/documents/{document_id}")
    def get_document(
        document_id: int, conn: sqlite3.Connection = Depends(read_conn)
    ) -> dict:
        return service.document_detail(conn, document_id)

    @app.get("/households/{household_id}/statements/{month}")
    def get_statement(
        household_id: int, month: str, conn: sqlite3.Connection = Depends(read_conn)
    ) -> dict:
        return service.household_statement(conn, household_id, month)

    @app.get("/households/{household_id}/adjustments")
    def get_adjustments(
        household_id: int, conn: sqlite3.Connection = Depends(read_conn)
    ) -> list[dict]:
        return service.household_adjustments(conn, household_id)

    @app.get("/audit")
    def get_audit(
        ref: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=2000),
        conn: sqlite3.Connection = Depends(read_conn),
    ) -> list[dict]:
        return service.audit_entries(conn, ref, limit)

    return app


app = create_app()
