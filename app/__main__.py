"""Run the settlement service: ``python -m app`` or ``uvicorn app.main:app``."""

from __future__ import annotations

import os

import uvicorn

from .db import DEFAULT_DB_PATH
from .main import create_app


def main() -> None:
    db_path = os.environ.get("SETTLEMENT_DB", str(DEFAULT_DB_PATH))
    app = create_app(db_path)
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"),
                port=int(os.environ.get("PORT", "8000")))


if __name__ == "__main__":
    main()
