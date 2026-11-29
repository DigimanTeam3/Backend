"""Public event endpoints: list (S02/S03), 3D map (S04), detail (S05).

The list reads a token leniently (`LenientUser`: a bad one is "not signed in", D13) and
the detail strictly (`OptionalUser`: a bad one is a 401); both only use it for flags.

Query values are declared as plain strings and validated in
`app.services.events`, so every bad value is `400 INVALID_PARAMETER` with `field`.
`/map` is declared before `/{eventId}` so it is not taken as an id.
"""

from typing import Annotated

from fastapi import APIRouter, Path, Query

from app.core.security import LenientUser, OptionalUser
from app.db.supabase import SupabaseDep
from app.schemas.base import PageResponse
from app.schemas.event import EventDetail, EventListItem, EventMapResponse
from app.services import events as event_service

router = APIRouter(prefix="/events", tags=["events"])

QueryStr = str | None


@router.get("", response_model=PageResponse[EventListItem])
def list_events(
    supabase: SupabaseDep,
    user_id: LenientUser,
    keyword: Annotated[QueryStr, Query()] = None,
    category: Annotated[QueryStr, Query()] = None,
    area: Annotated[QueryStr, Query()] = None,
    date_from: Annotated[QueryStr, Query(alias="dateFrom")] = None,
    date_to: Annotated[QueryStr, Query(alias="dateTo")] = None,
    sort: Annotated[QueryStr, Query()] = None,
    lat: Annotated[QueryStr, Query()] = None,
    lng: Annotated[QueryStr, Query()] = None,
    bbox: Annotated[QueryStr, Query()] = None,
    page: Annotated[QueryStr, Query()] = None,
    size: Annotated[QueryStr, Query()] = None,
) -> PageResponse[EventListItem]:
    params = event_service.parse_list_query(
        keyword=keyword,
        category=category,
        area=area,
        date_from=date_from,
        date_to=date_to,
        sort=sort,
        lat=lat,
        lng=lng,
        bbox=bbox,
        page=page,
        size=size,
    )
    return event_service.list_events(supabase, params, user_id)


@router.get("/map", response_model=EventMapResponse)
def list_map_events(
    supabase: SupabaseDep,
    min_lat: Annotated[QueryStr, Query(alias="minLat")] = None,
    min_lng: Annotated[QueryStr, Query(alias="minLng")] = None,
    max_lat: Annotated[QueryStr, Query(alias="maxLat")] = None,
    max_lng: Annotated[QueryStr, Query(alias="maxLng")] = None,
) -> EventMapResponse:
    bounds = event_service.parse_map_bounds(
        min_lat=min_lat, min_lng=min_lng, max_lat=max_lat, max_lng=max_lng
    )
    return event_service.list_map_events(supabase, bounds)


@router.get("/{eventId}", response_model=EventDetail)
def get_event(
    supabase: SupabaseDep,
    user_id: OptionalUser,
    event_id: Annotated[str, Path(alias="eventId")],
) -> EventDetail:
    parsed_id = event_service.parse_event_id(event_id)
    return event_service.get_event_detail(supabase, parsed_id, user_id)
