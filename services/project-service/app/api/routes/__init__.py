"""API v1 route exports for Project Service."""

from app.api.routes.applications import router as applications_router
from app.api.routes.assignments import router as assignments_router
from app.api.routes.projects import router as projects_router

__all__ = ["applications_router", "assignments_router", "projects_router"]
