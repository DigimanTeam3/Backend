"""Participation and GPS arrival-verification routes (S09-S10).

Handlers are plain `def`: the Supabase client is blocking, so FastAPI runs them in
its threadpool. The request's coordinates go straight to the service and are not
stored or logged here (INV-6).
"""

from typing import Annotated

from fastapi import APIRouter, Path, Response, status

from app.core.security import CurrentUser
from app.db.supabase import SupabaseDep
from app.schemas.participation import Participation, VerifyRequest, VerifyResponse
from app.services import participations as service

router = APIRouter(tags=["participations"])

# Ids are Postgres BIGINT: out-of-range values are a 400 with the camelCase field, not a
# 500 from PostgREST (R20).
BIGINT_MAX = 2**63 - 1
EventId = Annotated[int, Path(alias="eventId", ge=1, le=BIGINT_MAX)]
ParticipationId = Annotated[int, Path(alias="participationId", ge=1, le=BIGINT_MAX)]


@router.post(
    "/events/{eventId}/participation",
    response_model=Participation,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"model": Participation, "description": "Already joined"}},
)
def create_participation(
    event_id: EventId,
    user_id: CurrentUser,
    supabase: SupabaseDep,
    response: Response,
) -> Participation:
    """Join an event: 201 when the row is created, 200 when it already exists."""
    participation, created = service.create_participation(
        supabase, user_id=user_id, event_id=event_id
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return participation


@router.get("/events/{eventId}/participation", response_model=Participation)
def get_participation(
    event_id: EventId,
    user_id: CurrentUser,
    supabase: SupabaseDep,
) -> Participation:
    return service.get_participation(supabase, user_id=user_id, event_id=event_id)


@router.post("/participations/{participationId}/verify", response_model=VerifyResponse)
def verify_participation(
    participation_id: ParticipationId,
    body: VerifyRequest,
    user_id: CurrentUser,
    supabase: SupabaseDep,
) -> VerifyResponse:
    return service.verify_participation(
        supabase,
        user_id=user_id,
        participation_id=participation_id,
        latitude=body.latitude,
        longitude=body.longitude,
        accuracy=body.accuracy,
    )
