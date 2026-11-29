"""Event favorites (D13): `POST|DELETE /api/events/{eventId}/favorite`, `GET /api/me/favorites`.

Every route needs a signed-in user (guest or LINE). `eventId` is parsed exactly as the
event detail route parses it, so a bad or unknown id gets the same answer there and here.
"""

from typing import Annotated

from fastapi import APIRouter, Path

from app.api.routes.rewards import PageQuery, SizeQuery
from app.core.security import CurrentUser
from app.db.supabase import SupabaseDep
from app.schemas.base import PageResponse
from app.schemas.event import EventListItem
from app.schemas.favorite import FavoriteState
from app.services import events as event_service
from app.services import favorites as favorite_service

router = APIRouter(tags=["favorites"])

EventIdPath = Annotated[str, Path(alias="eventId")]


@router.post("/events/{eventId}/favorite", response_model=FavoriteState)
def add_favorite(
    user_id: CurrentUser, supabase: SupabaseDep, event_id: EventIdPath
) -> FavoriteState:
    parsed_id = event_service.parse_event_id(event_id)
    return favorite_service.add_favorite(supabase, user_id, parsed_id)


@router.delete("/events/{eventId}/favorite", response_model=FavoriteState)
def remove_favorite(
    user_id: CurrentUser, supabase: SupabaseDep, event_id: EventIdPath
) -> FavoriteState:
    parsed_id = event_service.parse_event_id(event_id)
    return favorite_service.remove_favorite(supabase, user_id, parsed_id)


@router.get("/me/favorites", response_model=PageResponse[EventListItem])
def list_my_favorites(
    user_id: CurrentUser,
    supabase: SupabaseDep,
    page: PageQuery = 1,
    size: SizeQuery = 20,
) -> PageResponse[EventListItem]:
    return favorite_service.list_favorites(supabase, user_id, page, size)
