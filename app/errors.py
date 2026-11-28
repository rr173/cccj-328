"""Domain errors mapped to HTTP status codes by the API layer."""

from __future__ import annotations


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class InvalidInput(Exception):
    pass


class MonthGap(Exception):
    """The month cannot be settled because inputs are missing."""

    def __init__(self, gaps: dict):
        super().__init__("month has unsettled days")
        self.gaps = gaps
