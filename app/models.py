"""Request models and strict input validation."""

from __future__ import annotations

import re
from datetime import date

from pydantic import BaseModel, Field, StrictInt, field_validator

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def parse_iso_day(value: str) -> date:
    if not isinstance(value, str) or DAY_RE.match(value) is None:
        raise ValueError("day must be an ISO date in YYYY-MM-DD form")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:  # pragma: no cover - regex already narrows this
        raise ValueError("day is not a valid calendar date") from exc


class HouseholdUpsert(BaseModel):
    share: StrictInt = Field(gt=0, description="positive integer quota share")
    name: str | None = Field(default=None, max_length=200)


class HouseholdPatch(BaseModel):
    share: StrictInt | None = Field(default=None, gt=0)
    name: str | None = Field(default=None, max_length=200)


class MeterCreate(BaseModel):
    label: str = Field(min_length=1, max_length=100)


class TransferRequest(BaseModel):
    household_id: StrictInt | None = Field(
        default=None,
        description="household taking over from effective_date; null vacates the meter",
    )
    effective_date: str

    @field_validator("effective_date")
    @classmethod
    def _validate_day(cls, value: str) -> str:
        return parse_iso_day(value).isoformat()


class OwnershipCorrectionRequest(BaseModel):
    day: str
    household_id: StrictInt | None = Field(
        default=None, description="owner of that single day; null leaves it unowned"
    )

    @field_validator("day")
    @classmethod
    def _validate_day(cls, value: str) -> str:
        return parse_iso_day(value).isoformat()


class ReadingUpsert(BaseModel):
    usage: StrictInt = Field(ge=0, description="non-negative integer kWh for the day")


class GenerationUpsert(BaseModel):
    generation: StrictInt = Field(ge=0)


class IssueRequest(BaseModel):
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)
    note: str | None = Field(default=None, max_length=500)
