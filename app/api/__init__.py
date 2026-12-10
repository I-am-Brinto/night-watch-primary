"""FastAPI HTTP route modules for Night Watch."""

from app.api.decide import router as decide_router
from app.api.health import router as health_router

__all__ = ["decide_router", "health_router"]
