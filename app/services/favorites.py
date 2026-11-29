"""Event favorites (D13): a heart a signed-in user puts on an event.

Rows live in `favorites` (`0009_favorites.sql`), keyed by `(user_id, event_id)`. Both writes
are idempotent: a second heart is `ON CONFLICT DO NOTHING`, so the first `created_at`
stays, and removing a heart that is not there is a no-op.
"""

from typing import Any

from postgrest.exceptions import APIError
from supabase import Client

from app.schemas.base import PageResponse
from app.schemas.event import EventListItem
from app.schemas.favorite import FavoriteState
from app.services import events as event_service

_UNIQUE_VIOLATION = "23505"  # the other tap of a double tap stored the row first
_FOREIGN_KEY_VIOLATION = "23503"  # the event was deleted after the existence check


def _require_event(db: Client, event_id: int) -> None:
    """The same `404 EVENT_NOT_FOUND` the detail route gives for an unknown id."""
    rows = db.table("events").select("id").eq("id", event_id).limit(1).execute().data
    if not rows:
        raise event_service._event_not_found()


def add_favorite(db: Client, user_id: int, event_id: int) -> FavoriteState:
    _require_event(db, event_id)
    try:
        db.table("favorites").upsert(
            {"user_id": user_id, "event_id": event_id},
            on_conflict="user_id,event_id",
            ignore_duplicates=True,
        ).execute()
    except APIError as exc:
        if exc.code == _FOREIGN_KEY_VIOLATION:
            raise event_service._event_not_found() from None
        if exc.code != _UNIQUE_VIOLATION:
            raise
    return FavoriteState(event_id=event_id, is_favorite=True)


def remove_favorite(db: Client, user_id: int, event_id: int) -> FavoriteState:
    _require_event(db, event_id)
    db.table("favorites").delete().eq("user_id", user_id).eq("event_id", event_id).execute()
    return FavoriteState(event_id=event_id, is_favorite=False)


def _favorite_page(
    db: Client, user_id: int, page: int, size: int
) -> tuple[list[dict[str, Any]], int]:
    """One page of the user's hearts, newest first then the larger event id, and the total."""

    def build() -> Any:
        return (
            db.table("favorites")
            .select("event_id,created_at", count="exact")
            .eq("user_id", user_id)
        )

    start = (page - 1) * size
    query = build().order("created_at", desc=True).order("event_id", desc=True)
    try:
        result = query.range(start, start + size - 1).execute()
    except APIError as exc:
        if exc.code != "PGRST103":  # an offset past the last row (HTTP 416)
            raise
        return [], int(build().limit(1).execute().count or 0)
    return result.data or [], int(result.count or 0)


def list_favorites(db: Client, user_id: int, page: int, size: int) -> PageResponse[EventListItem]:
    """`GET /api/me/favorites`: event list items with `isFavorite: true`; ended events stay."""
    rows, total = _favorite_page(db, user_id, page, size)
    ids = [int(row["event_id"]) for row in rows]
    events: dict[int, dict[str, Any]] = {}
    if ids:
        found = (
            db.table("events").select(event_service.SUMMARY_COLUMNS).in_("id", ids).execute().data
        )
        events = {int(row["id"]): row for row in found or []}
    counts = event_service.companion_counts(db, events)
    # The FK cascades on event delete, so a missing event only means a concurrent delete.
    items = [
        EventListItem(
            **event_service._summary_fields(events[event_id], counts.get(event_id, 0)),
            distance=None,
            is_favorite=True,
            **event_service.organizer_fields(events[event_id]),
        )
        for event_id in ids
        if event_id in events
    ]
    return PageResponse[EventListItem](items=items, page=page, size=size, total=total)
