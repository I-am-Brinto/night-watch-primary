"""Night Watch FastAPI application entrypoint.

Run with EXACTLY ONE worker while session state is process-local:
    uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1
"""

from __future__ import annotations

import logging
import os

from fastapi import FastAPI

from app.api.decide import router as decide_router
from app.api.health import router as health_router
from app.core.event_router import process_ordered_event
from app.core.event_sequencer import EventSequencer
from app.core.session_manager import SessionManager


def _configure_logging() -> None:
    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def create_app() -> FastAPI:
    """Create a fresh, isolated Night Watch FastAPI application instance."""
    _configure_logging()
    app = FastAPI(
        title="Night Watch — Byte City Rule Engine",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    session_manager = SessionManager()
    sequencer = EventSequencer(
        session_manager=session_manager,
        processor=process_ordered_event,
    )
    app.state.session_manager = session_manager
    app.state.sequencer = sequencer
    app.state.submit_event = sequencer.submit_event

    app.include_router(health_router)
    app.include_router(decide_router)
    return app


app = create_app()
