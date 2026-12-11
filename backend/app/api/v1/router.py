"""Version 1 API router."""

from fastapi import APIRouter, Request

from app.api.v1 import (
    auth,
    director,
    events,
    knowledge,
    maintenance,
    models,
    production,
    projects,
    review_editing,
    storyboard,
)

api_router = APIRouter()

api_router.include_router(auth.router)
api_router.include_router(projects.router)
api_router.include_router(director.router)
api_router.include_router(knowledge.router)
api_router.include_router(production.router)
api_router.include_router(storyboard.router)
api_router.include_router(review_editing.router)
api_router.include_router(models.router)
api_router.include_router(events.router)
api_router.include_router(maintenance.router)


@api_router.get("/status", tags=["system"])
async def api_status(request: Request) -> dict[str, str]:
    """Lightweight API surface probe."""
    return {
        "status": "ok",
        "api": "v1",
        "runtime_admission_mode": request.app.state.settings.runtime_admission_mode,
    }
