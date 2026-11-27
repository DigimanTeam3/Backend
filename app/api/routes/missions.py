"""Mission routes: `GET /events/{eventId}/missions`, `POST /missions/{missionId}/submissions`.

Routes are plain `def` because the Supabase client is blocking; FastAPI runs them in its
thread pool. All logic lives in `app.services.missions`.
"""

from typing import Annotated

from fastapi import APIRouter, Path, status

from app.core.security import CurrentUser, OptionalUser
from app.db.supabase import SupabaseDep
from app.schemas.mission import MissionList, SubmissionCreate, SubmissionResponse
from app.services import missions as missions_service

router = APIRouter(tags=["missions"])

# Ids are Postgres BIGINT: out-of-range values are a 400 with the camelCase field, not a
# 500 from PostgREST (R20).
BIGINT_MAX = 2**63 - 1
EventId = Annotated[int, Path(alias="eventId", ge=1, le=BIGINT_MAX)]
MissionId = Annotated[int, Path(alias="missionId", ge=1, le=BIGINT_MAX)]


@router.get("/events/{eventId}/missions", response_model=MissionList)
def list_event_missions(
    event_id: EventId,
    user_id: OptionalUser,
    supabase: SupabaseDep,
) -> MissionList:
    """Published missions in `sort_order`; progress and `mySubmission` when logged in."""
    return missions_service.list_missions(supabase, event_id=event_id, user_id=user_id)


@router.post(
    "/missions/{missionId}/submissions",
    response_model=SubmissionResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_mission_submission(
    mission_id: MissionId,
    body: SubmissionCreate,
    user_id: CurrentUser,
    supabase: SupabaseDep,
) -> SubmissionResponse:
    """Submit a photo or text mission; may unlock the complete badge and experience card."""
    return missions_service.submit_mission(
        supabase, user_id=user_id, mission_id=mission_id, body=body
    )
