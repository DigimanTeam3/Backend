from fastapi import APIRouter

from app.api.routes import (
    auth,
    events,
    experience_cards,
    health,
    me,
    missions,
    participations,
    recruitments,
    uploads,
)

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(auth.router)
api_router.include_router(me.router)
api_router.include_router(events.router)
api_router.include_router(recruitments.router)
api_router.include_router(participations.router)
api_router.include_router(missions.router)
api_router.include_router(experience_cards.router)
api_router.include_router(uploads.router)
